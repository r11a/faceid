"""7.6.10: cameras without a door never ask, Camera Path keeps real returns, the final answer counts."""
import os
import time
import unittest
from datetime import timedelta
from unittest.mock import Mock, patch
from uuid import uuid4

from door_pool import use_doors
from app import access1_sightings
from app.audit import AuditStore
from app.native_source import AWAY_SECONDS, VISIT_MAX_GAP
import test_767 as loop
import test_768 as minutes


class Minutes(loop.DoorCamera):
    """Minutes at a real camera: the real trigger, observer, decision, history and Camera Path query."""
    _base = minutes.DoorTests
    WHO, ALICE, POSTER = _base.WHO, _base.ALICE, _base.POSTER
    save, recognize, look = staticmethod(_base.save), _base.recognize, _base.look

    def setUp(self):
        edition = patch.dict(os.environ, {'FACEID_EDITION': 'standalone', 'FACEID_RECORDER': 'external'})
        edition.start(); self.addCleanup(edition.stop)
        self.camera = str(uuid4())
        self._base.setUp(self)
        self.m._quality = lambda *args: minutes.CLEAR
        self.p.audit = self.audit = AuditStore(self.root / 'events.db')
        self.integration.options = {'enabled': True, 'paired': True}
        self.integration.config.update(cameras={'front': self.camera}, direct_cameras=['front'])
        self.p.camera_profiles.sighting_origin = lambda camera: (True, 0)
        self.integration.person_id('alice')         # Access1 has read the directory
        self.assign(self.camera)
        self.started = access1_sightings.datetime.now(access1_sightings.timezone.utc) - timedelta(hours=1)

    def assign(self, *cameras):
        use_doors(self.integration, *cameras)

    def path(self, slug='alice'):
        """What Camera Path shows for this person."""
        query = access1_sightings.Query(
            person_id=self.integration.person_id(slug), camera_ids=[self.camera], limit=50,
            start_utc=self.started.isoformat(), end_utc=(self.started + timedelta(hours=8)).isoformat())
        return access1_sightings.search(self.audit, self.integration.config['instance_id'], query)['items']

    def events(self):
        with self.audit._connection() as con:
            return con.execute("SELECT COUNT(*) FROM events WHERE status='recognized'").fetchone()[0]


class ObservationCameraTests(Minutes, unittest.TestCase):
    def test_a_camera_on_no_door_is_recognized_and_kept_but_never_asks(self):
        for assigned in ((), None, (str(uuid4()),)):
            with self.subTest(assigned=assigned):
                if assigned is None:        # Access1 has not sent a list yet
                    self.integration._doors, self.integration.doors_verified = None, False
                else:
                    self.assign(*assigned)
                before = len(self.path()), self.events()
                with patch.object(self.integration, 'enqueue') as enqueue:
                    self.look(3, self.ALICE)
                    self.look(12)
                enqueue.assert_not_called()
                self.assertTrue(self.integration._queue.empty())
                self.integration.transport.call.assert_not_called()
                self.assertEqual((len(self.path()), self.events()), (before[0] + 1, before[1] + 1))
        self.assertFalse(self.m.native.claims)

    def test_a_camera_that_gets_a_door_asks_from_the_next_visit(self):
        self.assign()
        self.assertEqual(self.look(3, self.ALICE), [])
        self.look(12)
        self.assign(self.camera)
        self.assertEqual(self.look(3, self.ALICE), ['alice'])
        self.look(12)
        self.assign()
        self.assertEqual(self.look(3, self.ALICE), [])

    def test_the_worker_sends_nothing_after_the_door_was_taken_away(self):
        self.integration.enqueue({'event_id': 'one', 'slug': 'alice', 'camera': 'front'})
        self.assign()
        event = self.integration._queue.get_nowait()
        event.update(evidence_source='bounded_local_stream', liveness_confirmed=True, evidence_ts=time.time())
        with patch.object(self.m, 'evidence', return_value=(5, 'ok')):
            self.assertEqual(self.integration.present(event, defer=True)['reason'], 'camera_not_on_a_door')
        self.integration.transport.call.assert_not_called()


class VisitTests(Minutes, unittest.TestCase):
    def test_a_real_return_within_the_grouping_time_is_shown(self):
        for with_door in (True, False):
            with self.subTest(with_door=with_door):
                self.assign(*([self.camera] if with_door else []))
                self.look(AWAY_SECONDS + 1)
                before = len(self.path())
                self.look(3, self.ALICE); self.look(20); self.look(3, self.ALICE); self.look(20)
                self.assertEqual(len(self.path()), before + 2)
        with self.audit._connection() as con:       # the history still groups them
            grouped = con.execute("SELECT occurrence FROM events WHERE status='recognized' ORDER BY start_ts").fetchall()
        self.assertEqual([row[0] for row in grouped], ['arrival'] + ['presence_update'] * 3)

    def test_somebody_who_stays_has_one_entry(self):
        for _ in range(4):
            self.look(5, self.ALICE)
            self.look(4)                            # turned away: no face at all for four seconds
        self.look(400, self.ALICE)                  # longer than the grouping time
        self.look(4); self.look(5, self.ALICE)
        self.assertGreater(self.events(), 3)
        self.assertEqual(len(self.path()), 1)

    def test_beside_others_the_same_rule_counts(self):
        self.look(3, self.ALICE, self.POSTER)
        self.look(8, self.POSTER); self.look(3, self.ALICE, self.POSTER)
        self.assertEqual(len(self.path()), 1)
        self.look(12, self.POSTER); self.look(3, self.ALICE, self.POSTER)
        self.assertEqual(len(self.path()), 2)

    def test_lost_video_is_no_departure(self):
        self.look(3, self.ALICE)
        self.look(60, video=False)
        self.look(3, self.ALICE)
        self.assertEqual((self.events(), len(self.path())), (2, 1))
        self.look(VISIT_MAX_GAP + 30, video=False)  # nobody knows what happened: shown as a new sighting
        self.look(3, self.ALICE)
        self.assertEqual(len(self.path()), 2)

    def test_back_from_another_camera_is_shown(self):
        self.look(3, self.ALICE)
        self.look(4)
        self.p.recognition_sessions.classify_visit('Alice', 'back', time.time(), 'elsewhere')
        self.look(3, self.ALICE)
        self.assertEqual(len(self.path()), 2)

    def test_a_request_that_was_not_sent_does_not_repeat_the_entry(self):
        self.look(3, self.ALICE)
        self.m.native.unclaim('front', 'alice', self.w.active)
        self.look(4); self.assertEqual(self.look(3, self.ALICE), ['alice'])
        self.assertEqual(len(self.path()), 1)


class RenewalTests(Minutes, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.addCleanup(self.integration.journal._con.close)

    @patch('app.mqtt_listener.ENTRY8_DOOR', True)
    def test_return_needs_two_seconds_of_continuous_empty_frames(self):
        with patch.object(self.integration, 'enqueue', wraps=self.integration.enqueue) as enqueue:
            self.assertEqual(self.look(12, self.ALICE), ['alice'])
            self.look(2)  # 8 samples at 4 Hz span only 1.75 seconds
            self.assertEqual(self.look(3, self.ALICE), [])
            self.look(1.5)
            self.look(5, video=False)
            self.look(1.5)
            self.assertEqual(self.look(3, self.ALICE), [])
            for _ in range(2):
                self.look(2.25)  # nine samples spanning two full seconds
                self.assertEqual(self.look(3, self.ALICE), ['alice'])
            requests = [item.args[0] for item in enqueue.call_args_list]
            self.assertEqual(len({event['path_visit'] for event in requests}), 3)

    def test_the_capture_says_why_a_person_may_ask_again(self):
        with patch('app.mqtt_listener.capture_emit') as emit:
            def renewed():
                found = [(call.kwargs['reason'], round(call.kwargs['interval_ms'] / 1000)) for call in emit.call_args_list
                         if call.args[3] == 'access1_request_renewed']
                emit.reset_mock()
                return found
            self.look(3, self.ALICE, self.POSTER)
            self.assertEqual(renewed(), [])
            self.look(11, self.POSTER); self.look(3, self.ALICE, self.POSTER)
            (reason, seconds), = renewed()
            self.assertEqual((reason, 13 <= seconds <= 15), ('person_away', True))
            self.look(3); self.look(3, self.ALICE)
            self.assertEqual([reason for reason, _ in renewed()], ['door_area_empty'])


class FinalAnswerTests(loop.DoorCamera, unittest.TestCase):
    def submit(self, *answers):
        """The POST answers first, every further answer is one later question."""
        self.confirmed()
        event = self.integration._queue.get_nowait()
        self.integration.transport.call.side_effect = [
            {'status': status, 'reason': reason, 'execution_confirmed': False, 'door_open_confirmed': False}
            for status, reason in answers]
        with patch('app.access1.time.sleep'):
            return self.integration.present(event)

    def confirmed(self):
        w = self.door()
        self.open_event(w); self.see(w, 100); self.see(w, 100)

    def test_a_command_that_is_still_running_is_asked_for_again(self):
        result = self.submit(('pending', 'authorized'), ('unconfirmed', 'authorized'), ('unconfirmed', 'authorized'),
                             ('accepted', 'ha_command_accepted'))
        self.assertEqual((result['state'], result['reason'], result['execution_confirmed'], result['door_open_confirmed']),
                         ('accepted', 'ha_command_accepted', False, False))
        self.assertEqual([call.args[0] for call in self.integration.transport.call.call_args_list], ['POST', 'GET', 'GET', 'GET'])

    def test_without_an_answer_it_stays_unconfirmed(self):
        self.integration.transport.call.side_effect = None
        job = {'event': {'event_id': 'one'}, 'request_id': 'r', 'result': {'status': 'unconfirmed', 'reason': 'authorized'},
               'failure_reason': None, 'transport': self.integration.transport, 'deadline': time.time() - 1,
               'monotonic_deadline': time.monotonic() - 1, 'started': time.perf_counter()}
        self.assertEqual(self.integration._poll_result(job)['state'], 'unconfirmed')
        self.integration.transport.call.assert_not_called()


if __name__ == '__main__':
    unittest.main()
