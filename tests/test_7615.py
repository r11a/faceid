"""7.6.15: Access1 can ask which door request a sighting belongs to and when the person was last seen."""
import json
import time
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import UUID, uuid5

from fastapi.testclient import TestClient

from app import access1_sightings
from app.access1_sightings import door_event_id, micros
import test_7610 as days
import test_access1_sightings as paths


class Timeline(days.Minutes):
    """A real camera as in test_7610, asked the way Access1 r37 asks."""
    BOB = ('bob', 100, True)
    PHOTO = ('alice', 100, False)
    STRANGER = ('stranger', 100, True)

    def setUp(self):
        super().setUp()
        self.integration.person_id('bob')
        self.asked, queued = [], self.queued

        def recorded():
            events = list(queued())
            self.asked += events
            return events
        self.queued = recorded

    def timeline(self, slug='alice'):
        query = access1_sightings.Query(
            person_id=self.integration.person_id(slug), camera_ids=[self.camera], limit=50,
            start_utc=self.started.isoformat(), end_utc=(self.started + timedelta(hours=8)).isoformat())
        return access1_sightings.search(self.audit, self.integration.config['instance_id'], query, details=True)['items']

    def seconds(self, item):
        """How long the person was seen in this sighting; None: not known."""
        if item['last_seen'] is None:
            return None
        return (datetime.fromisoformat(item['last_seen']) - datetime.fromisoformat(item['at'])).total_seconds()

    def sent(self):
        """The door requests of this camera, by the ID Access1 stores."""
        return [door_event_id(self.integration.config['instance_id'], event['event_id'], event['person_id'], event['camera_id'])
                for event in self.asked]


class LastSeenTests(Timeline, unittest.TestCase):
    def test_the_last_look_counts_and_never_the_end_of_the_wait(self):
        self.look(8, self.ALICE)
        self.assertIsNone(self.timeline()[0]['last_seen'])      # still there
        self.look(8)
        self.assertIsNone(self.timeline()[0]['last_seen'])      # may be back in a moment
        self.look(30)
        item, = self.timeline()
        self.assertTrue(6 <= self.seconds(item) <= 7.75, self.seconds(item))

    def test_somebody_who_walks_by_has_the_time_of_the_recognition(self):
        self.look(.75, self.ALICE)
        self.look(30)
        item, = self.timeline()
        self.assertEqual(item['last_seen'], item['at'])

    def test_turning_away_and_short_returns_belong_to_one_entry(self):
        self.look(3, self.ALICE); self.look(5); self.look(3, self.ALICE); self.look(1); self.look(4, self.ALICE)
        self.look(30)
        item, = self.timeline()
        self.assertTrue(14 <= self.seconds(item) <= 15.75, self.seconds(item))

    def test_back_after_eleven_seconds_is_another_entry(self):
        self.look(3, self.ALICE); self.look(11); self.look(3, self.ALICE); self.look(30)
        first, second = self.timeline()
        for item in (first, second):
            self.assertTrue(1 <= self.seconds(item) <= 2.75, self.seconds(item))

    def test_camera_two_three_two_within_ten_seconds(self):
        self.look(4, self.ALICE)
        self.look(3)
        self.p.recognition_sessions.classify_visit('Alice', 'back', time.time(), 'elsewhere')
        self.look(2, self.ALICE)
        first = self.timeline()[0]                              # already over, whatever comes next
        self.assertTrue(2 <= self.seconds(first) <= 3.75, self.seconds(first))
        self.look(6, self.ALICE); self.look(30)
        again, second = self.timeline()
        self.assertEqual(again, first)                          # the second appearance extends only itself
        self.assertLess(datetime.fromisoformat(first['last_seen']), datetime.fromisoformat(second['at']))
        self.assertTrue(6 <= self.seconds(second) <= 7.75, self.seconds(second))

    def test_whoever_takes_the_place_does_not_extend_it(self):
        for gap in (0, .25, 1, 4):
            for other in (self.BOB, self.STRANGER, *((self.PHOTO,) if gap else ())):
                with self.subTest(gap=gap, other=other):
                    before = len(self.timeline())
                    self.look(4, self.ALICE); self.look(gap); self.look(20, other); self.look(30)
                    item = self.timeline()[before]
                    self.assertEqual(len(self.timeline()), before + 1)
                    self.assertTrue(2 <= self.seconds(item) <= 3.75, self.seconds(item))

    def test_known_limit_a_photo_in_the_very_place_without_an_empty_picture(self):
        # Only a liveness check of every later look could tell, and that would cost the recognition time.
        calls = self.p.liveness.analyze
        self.look(4, self.ALICE)
        before = calls.call_count
        self.look(6, self.PHOTO)
        self.assertEqual(calls.call_count, before)
        self.look(30)
        item, = self.timeline()
        self.assertTrue(8 <= self.seconds(item) <= 9.75, self.seconds(item))

    def test_an_unclear_match_does_not_extend_it(self):
        for unclear in ('same', None, 'stranger'):
            with self.subTest(unclear=unclear):
                before = len(self.timeline())
                self.look(4, self.ALICE)
                with patch.object(self.m, 'compare', return_value=unclear):
                    self.look(1.5 if unclear == 'stranger' else 6, self.ALICE)
                self.look(30)
                self.assertTrue(2 <= self.seconds(self.timeline()[before]) <= 3.75, self.timeline()[before])

    def test_the_own_portrait_on_the_wall_does_not_extend_it(self):
        portrait = ('alice', 600, False)
        self.look(5, portrait); self.look(4, self.ALICE, portrait); self.look(40, portrait)
        item, = self.timeline()
        self.assertTrue(2 <= self.seconds(item) <= 3.75, self.seconds(item))

    def test_two_people_each_have_their_own_time(self):
        beside = ('bob', 600, True)
        self.look(3, self.ALICE, beside); self.look(6, beside); self.look(30)
        alice, bob = self.timeline('alice')[0], self.timeline('bob')[0]
        self.assertTrue(1 <= self.seconds(alice) <= 2.75 and 7 <= self.seconds(bob) <= 8.75, (alice, bob))

    def test_faces_that_cross_leave_the_time_open_until_seen_again(self):
        self.look(3, self.ALICE, ('bob', 600, True))
        self.look(.5, ('alice', 100, True), ('bob', 120, True))
        self.look(30)
        self.assertIsNone(self.timeline()[0]['last_seen'])
        self.look(3, self.ALICE, ('bob', 600, True)); self.look(.5, ('alice', 100, True), ('bob', 120, True))
        self.look(4, self.ALICE, ('bob', 600, True)); self.look(30)
        self.assertIsNotNone(self.timeline()[-1]['last_seen'])

    def test_lost_video_and_a_stopped_camera_leave_the_time_open(self):
        self.look(3, self.ALICE); self.look(5, video=False); self.look(30)
        self.assertIsNone(self.timeline()[0]['last_seen'])
        self.look(3, self.ALICE); self.look(5, video=False); self.look(3, self.ALICE); self.look(30)
        self.assertEqual(len(self.timeline()), 2)
        self.assertGreater(self.seconds(self.timeline()[1]), 8)     # seen again after the gap
        self.look(3, self.ALICE)
        self.w.end('camera_changed')
        self.look(30)
        self.assertIsNone(self.timeline()[-1]['last_seen'])

    def test_a_restart_leaves_the_time_open(self):
        self.look(3, self.ALICE)                                    # FaceID stops here: no end is written
        self.clock += 60
        self.assertIsNone(self.timeline()[0]['last_seen'])

    def test_a_long_stay_is_known_although_its_event_left_the_memory(self):
        self.look(700, self.ALICE)
        self.p.events.clear()
        self.look(5, self.ALICE); self.look(30)
        self.assertGreater(self.seconds(self.timeline()[0]), 700)

    def test_one_queued_write_a_visit_and_no_more_model_work(self):
        self.look(3, self.ALICE)
        before = self.p.liveness.analyze.call_count
        with patch.object(self.p, '_audit_later', wraps=self.p._audit_later) as later, \
                patch.object(self.m, 'compare', wraps=self.m.compare) as looks:
            self.look(20, self.ALICE); self.look(30)
        writes = [call for call in later.call_args_list if call.args[0] == self.audit.sighting_left]
        self.assertEqual((len(writes), writes[0].kwargs), (1, {}))      # may be dropped under load; nothing waits
        self.assertEqual(self.p.liveness.analyze.call_count, before)    # no liveness after the recognition
        self.assertLessEqual(looks.call_count, 20)                      # the one look a second of 7.6.8
        self.gallery.match_ignored_detail.side_effect = lambda vector: (
            (.55, None, 'poster') if vector[self.WHO['stranger']] > .5 else (0.0, None, None))
        with patch.object(self.audit, 'sighting_left') as write:
            self.look(5, self.STRANGER); self.look(5)                   # an ignored face
        write.assert_not_called()

    def test_the_home_assistant_edition_writes_nothing(self):
        with patch.object(access1_sightings.edition, 'standalone', return_value=False), \
                patch.object(self.audit, 'sighting_left') as write:
            self.look(3, self.ALICE); self.look(30)
        write.assert_not_called()


class DoorEventTests(Timeline, unittest.TestCase):
    def test_the_id_is_the_one_of_the_request(self):
        self.look(3, self.ALICE, ('bob', 600, True)); self.look(30)
        self.assertEqual({self.timeline('alice')[0]['door_event_id'], self.timeline('bob')[0]['door_event_id']}, set(self.sent()))
        item, event = self.timeline()[0], next(e for e in self.asked if e['slug'] == 'alice')
        instance = self.integration.config['instance_id']
        self.assertEqual(item['door_event_id'], str(uuid5(UUID(instance), json.dumps(
            [event['event_id'], event['person_id'], event['camera_id']]))))         # the same as before 7.6.15
        self.assertEqual(item['event_id'], event['event_id'])

    def test_returns_after_one_five_and_eleven_seconds(self):
        for away, requests, entries in ((1, 1, 1), (5, 2, 1), (11, 2, 2)):
            with self.subTest(away=away):
                before = len(self.timeline())
                self.asked.clear()
                self.look(3, self.ALICE); self.look(away); self.look(3, self.ALICE); self.look(30)
                ids = [item['door_event_id'] for item in self.timeline()[before:]]
                self.assertEqual((len(self.sent()), len(ids)), (requests, entries))
                self.assertEqual(ids, self.sent()[:entries])        # the rest are rows of their own in Access1

    def test_a_retry_after_an_unsent_request_has_another_id(self):
        self.look(3, self.ALICE)
        self.m.native.unclaim('front', 'alice', self.w.active)
        self.look(4); self.look(3, self.ALICE); self.look(30)
        item, = self.timeline()
        self.assertEqual(len(set(self.sent())), 2)
        self.assertEqual(item['door_event_id'], self.sent()[0])
        self.assertGreater(self.seconds(item), 8)

    def test_a_camera_without_a_door_has_an_id_but_no_request(self):
        self.assign()
        self.look(3, self.ALICE); self.look(30)
        self.assertTrue(UUID(self.timeline()[0]['door_event_id']))
        self.assertEqual(self.sent(), [])


class AnswerTests(paths.Queries):
    """Every test of the present answer runs as well, unchanged."""
    ASK = {'Authorization': 'Bearer ' + 'x' * 40, 'X-Access1-Sightings': '2'}

    def left(self, eid, when):
        self.audit.sighting_left(eid, micros(self.now) + when)

    def test_only_version_two_gets_the_new_fields(self):
        self.record('one', self.a); self.left('one', 5_000_000)
        plain = self.fetch()
        self.assertEqual(set(plain.json()['items'][0]), {'person_id', 'camera_id', 'event_id', 'at'})
        for header in ('', '1', '3', '2, 2', 'x'):
            self.assertEqual(self.fetch({**self.ASK, 'X-Access1-Sightings': header}).content, plain.content)
        answer = self.fetch(self.ASK).json()
        item, = answer['items']
        self.assertEqual({key: item[key] for key in plain.json()['items'][0]}, plain.json()['items'][0])
        self.assertEqual((item['door_event_id'], item['last_seen']),
                         (door_event_id(self.instance, 'one', self.person, self.a),
                          (self.now + timedelta(seconds=5)).isoformat(timespec='microseconds')))
        self.assertEqual(self.fetch({'X-Access1-Sightings': '2'}).status_code, 401)

    def test_paging_is_the_same(self):
        for n in range(7):
            self.record(f'e{n}', self.a if n % 2 else self.b, n // 2)       # equal times too
        def pages(headers):
            found, after = [], None
            while True:
                page = self.fetch(headers, limit=2, after=after).json()
                found += [(row['event_id'], row['at'], row['camera_id']) for row in page['items']]
                if not page['more']:
                    return found
                after = {'at': page['items'][-1]['at'], 'event_id': page['items'][-1]['event_id']}
        self.assertEqual(pages(self.ASK), pages(None))
        self.assertEqual(len(pages(self.ASK)), 7)

    def test_which_recognitions_belong_to_an_entry(self):
        second = 1_000_000
        self.record('visit', self.a)
        for eid, cam, when, options in (('repeat', self.a, 4, {}), ('bob', self.a, 5, {'person': self.b}),
                                        ('elsewhere', self.b, 6, {}), ('corrected', self.a, 7, {}),
                                        ('next', self.a, 9, {}), ('later', self.a, 12, {})):
            self.record(eid, cam, when * second, occurrence='arrival' if eid in ('next', 'elsewhere') else 'presence_update', **options)
            self.left(eid, (when + 1) * second)
        self.left('visit', 0)
        with self.audit._connection() as con:
            con.execute("UPDATE events SET ground_truth='Bob' WHERE event_id='corrected'")
        seen = {row['event_id']: row['last_seen'] for row in self.fetch(self.ASK).json()['items']}
        at = lambda s: (self.now + timedelta(seconds=s)).isoformat(timespec='microseconds')
        self.assertEqual(seen, {'visit': at(5), 'elsewhere': at(7), 'next': at(13)})
        self.audit.sighting_left('later', 0)                        # not seen again after that recognition
        self.assertEqual({row['event_id']: row['last_seen'] for row in self.fetch(self.ASK).json()['items']}['next'], at(12))

    def test_a_large_history_is_searched_by_its_index(self):
        for eid, when in (('visit', 0), ('repeat', 4), ('next', 9)):
            self.record(eid, self.a, when, occurrence='presence_update' if eid == 'repeat' else 'arrival')
            self.left(eid, when)
        plans = []
        with self.audit._connection() as con:
            def execute(sql, args):
                plans.append([row[3] for row in con.execute('EXPLAIN QUERY PLAN ' + sql, args)])
                return con.execute(sql, args)
            access1_sightings.last_seen(SimpleNamespace(execute=execute), self.instance, self.person, self.a, micros(self.now), 'visit')
        self.assertEqual(len(plans), 2)
        for plan in plans:
            self.assertEqual(len(plan), 1)                              # no sorting either
            self.assertIn('USING INDEX events_sightings', plan[0])

    def test_rows_of_older_versions_have_no_time(self):
        self.record('old', self.a)
        self.assertIsNone(self.fetch(self.ASK).json()['items'][0]['last_seen'])

    def test_the_order_of_the_writes_does_not_matter(self):
        self.audit.start_event('early', 'camera-label', self.now.timestamp())
        self.left('early', 3_000_000)
        self.audit.finalize('early', 'recognized', person='Alice', occurrence='arrival')
        self.audit.attach_sighting('early', 'Alice', (self.instance, self.person, self.a, micros(self.now), 0))
        self.assertEqual(self.fetch(self.ASK).json()['items'][0]['last_seen'],
                         (self.now + timedelta(seconds=3)).isoformat(timespec='microseconds'))


if __name__ == '__main__':
    unittest.main()
