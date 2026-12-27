"""7.6.13: no request leaves or repeats while something changes, door lists arrive by message, and
the history keeps its limits. Codex's checks of 7.6.12 (18 Dec 2026) are among these."""
import gc
import json
import sqlite3
import threading
import time
import unittest
import weakref
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

import numpy as np

import test_7612 as fixture
import test_768 as door
import test_access1 as base
import test_stream_observation as stream
from app import access1 as access1_module, access1_pairing as pairing
from app.access1 import Access1Integration, SYNC_SECONDS
from app.access1_journal import DAMAGED_NAME, FILE_NAME, RequestJournal, merge_restored
from app.access1_transport import DoorListError
from door_pool import PAIRED as ACCESS1, doors, switch_on, use_doors
from app.audit import AuditStore
from app.face_search import FaceSearch
from app.history_writer import HistoryWriter
from app.mqtt_listener import EventProcessor, RECORDS_HARD_LIMIT
from app.native_source import AWAY_SECONDS, NativeSource


class Connector(unittest.TestCase):
    setUp, event, ready = base.Access1Tests.setUp, base.Access1Tests.event, base.Access1Tests.ready
    stream_event = fixture.RequestTests.stream_event

    def service(self):
        """Ready, with a real wake-up source and a person in front of the camera."""
        self.ready()
        self.integration.options = dict(ACCESS1)
        self.manager = self.processor.stream_observations
        self.manager.evidence.return_value = (5, 'ok')
        self.native = self.manager.native = NativeSource(Mock(), Mock(), pool=Mock(), clock=time.monotonic, wall=time.time)
        self.front = self.integration.config['cameras']['front']
        return self.integration

    def sync(self, *args, **kwargs):
        self.integration.transport.report_security.return_value = doors(*args, **kwargs)
        return self.integration._report_security_once()


class RequestTests(Connector):
    def test_a_session_that_ends_during_the_last_read_stops_the_request(self):
        c, checks = self.service(), []
        event, original = self.stream_event(), c.person_id

        def person_id(slug, **kwargs):
            checks.append(slug)
            if len(checks) == 3:
                self.manager.evidence.return_value = (None, 'session_inactive')
            return original(slug, **kwargs)
        c.person_id = person_id
        self.assertEqual(c.present(event)['reason'], 'session_inactive')
        self.assertEqual(len(checks), 3)
        c.transport.call.assert_not_called()

    def test_whatever_changes_while_the_request_waits_stops_it(self):
        def reassign(c): c._bindings = {self.front: 'door-b'}
        def revoke(c): use_doors(c)
        def reconnect(c): c.transport = Mock()
        def reject(c): c._reject(c.transport)
        def lose(c): c.claims_ready = False
        for change, reason in ((reassign, 'camera_reassigned'), (revoke, 'mapping_or_camera_changed'),
                               (reconnect, 'access1_connector_changed'), (reject, 'access1_credentials_invalid'),
                               (lose, 'request_journal_unavailable')):
            with self.subTest(reason=reason):
                base.Access1Tests.setUp(self)
                c = self.service()
                old, reserve = c.transport, c.journal.reserve

                def waiting(*args, **kwargs):
                    result = reserve(*args, **kwargs)
                    change(c)
                    return result
                c.journal.reserve = waiting
                self.assertEqual(c.present(self.stream_event())['reason'], reason)
                old.call.assert_not_called()
                self.assertEqual(c.journal.claims(), [])

    def test_a_queued_request_never_follows_to_another_access1(self):
        c = self.service()
        old = c.transport
        self.assertIsNotNone(c.enqueue(self.stream_event()))
        c.transport = Mock()
        self.assertEqual(c.present(c._queue.get_nowait())['reason'], 'access1_connector_changed')
        old.call.assert_not_called()
        c.transport.call.assert_not_called()

    def test_an_unchanged_request_leaves_once(self):
        c = self.service()
        self.assertIsNotNone(c.enqueue(self.stream_event()))
        self.assertEqual(c.present(c._queue.get_nowait())['state'], 'accepted')
        self.assertEqual(c.transport.call.call_count, 1)
        self.assertEqual(c.transport.call.call_args.args[2]['camera_binding'], 'door')

    def test_the_assignment_goes_with_the_request(self):
        c = self.service()
        self.assertTrue(self.sync(self.front, bindings={self.front: 'door-a'}))
        old = c.assignment('front')
        self.assertEqual(c.present(dict(self.stream_event(), assignment=old))['state'], 'accepted')
        self.assertEqual(c.transport.call.call_args.args[2]['camera_binding'], 'door-a')
        self.sync(self.front, bindings={self.front: 'door-b'})
        late = dict(self.stream_event(), event_id='late', assignment=old)
        self.assertEqual(c.present(late)['reason'], 'camera_reassigned')
        self.assertEqual(c.transport.call.call_count, 1)

    def test_a_request_access1_refuses_as_such_is_final_at_once(self):
        for status, reason in ((401, 'access1_credentials_invalid'), (422, 'access1_http_422')):
            with self.subTest(status=status):
                base.Access1Tests.setUp(self)
                c = self.service()
                self.sync(self.front, bindings={self.front: 'door-a'})
                c._security_changed.clear()
                c.transport.call.side_effect = ValueError(f'access1_http_{status}')
                result = c.present(self.stream_event(), defer=True)
                self.assertEqual((result['state'], result['reason']), ('blocked', reason))
                self.assertEqual([call.args[0] for call in c.transport.call.call_args_list], ['POST'])     # no GET
                self.assertEqual((c.journal.recent()[0]['state'], c.journal.claims()), ('blocked', []))
                self.assertTrue(c._security_changed.is_set())
                self.assertFalse(c.door_camera('front'))                # until a complete exchange
                self.assertEqual(c.assignment('front')[0], 'door-a')    # and never without its assignment
                self.sync(self.front)
                self.assertTrue(c.door_camera('front'))         # the credential works again

    def test_a_refused_credential_stops_requests_a_lost_connection_does_not(self):
        c = self.service()
        for failure, allowed in ((TimeoutError(), True), (ValueError('access1_http_503'), True),
                                 (ValueError('access1_http_401'), False)):
            c.transport.report_security.side_effect = failure
            self.assertFalse(c._report_security_once())
            self.assertEqual(c.door_camera('front'), allowed)
        self.assertIn('front', c.door_names)                    # stays on display
        self.assertIsNone(c.enqueue(self.stream_event()))

    def test_a_final_result_never_turns_back_into_pending(self):
        c = self.service()
        event = dict(self.stream_event(), _submission_order=17)
        looked, resume = threading.Event(), threading.Event()

        def state(request_id):
            looked.set()
            resume.wait(3)
            return 'pending'
        c.journal.state = state
        worker = threading.Thread(target=c._record_submission, args=(event, dict(state='pending', request_id='r')))
        worker.start()
        looked.wait(1)
        c._record_submission(event, dict(state='accepted', request_id='r'))
        resume.set()
        worker.join(4)
        self.assertEqual(c.last_submission['state'], 'accepted')


class RecoveryTests(Connector):
    def asked_before(self):
        c = self.service()
        c.journal.reserve('old', 'old-event', {}, camera='front', slug='alice', seconds=1)
        c.journal.update('old', 'accepted', {})
        c.claims_ready = c._claims_restored = False
        return c

    def test_an_event_from_before_the_recovery_never_asks(self):
        c = self.asked_before()
        self.assertFalse(c.door_camera('front'))                # so no claim is taken
        self.assertIsNone(c.enqueue(self.stream_event()))       # nor anything queued
        self.assertTrue(c.restore_claims())
        self.assertFalse(self.native.claim('front', 'alice', 'new-event'))

    def test_an_unsent_request_never_ends_an_older_claim(self):
        c = self.asked_before()
        self.native.on_release = c.journal.release_later
        self.assertTrue(self.native.claim('front', 'alice', 'new'))
        self.native.unclaim('front', 'alice', 'new')
        time.sleep(.2)
        self.assertEqual(c.journal.claims(), [('front', 'alice')])

    def test_another_request_of_the_same_visit_is_held(self):
        c = self.asked_before()
        c.claims_ready = True
        result = c.present(self.stream_event())
        self.assertEqual((result['state'], result['reason']), ('blocked', 'same_person_at_door'))
        c.transport.call.assert_not_called()
        self.assertEqual(c.journal.claims(), [('front', 'alice')])

    def test_who_comes_back_is_not_held_by_a_departure_still_to_be_written(self):
        c = self.asked_before()
        with c.journal._release_cond:
            c.journal._releases['front', 'alice'] = time.time()
        self.assertEqual(c.journal.reserve('next', 'e', {}, camera='front', slug='alice', seconds=1), 'reserved')
        c.journal.release('front', 'alice', time.time() - 1)    # an old departure, written late
        self.assertEqual(c.journal.claims(), [('front', 'alice')])

    def test_a_clock_that_is_set_back_holds_nobody(self):
        c = self.service()
        for number, hour in enumerate((0, -5, -9)):             # each visit under an earlier clock
            with patch('app.access1_journal.time.time', return_value=2e9 + hour * 3600):
                self.assertEqual(c.journal.reserve(f'r{number}', 'e', {}, camera='front', slug='alice', seconds=1), 'reserved')
                c.journal.release_later('front', 'alice')
        self.assertEqual(c.journal.reserve('last', 'e', {}, camera='front', slug='alice', seconds=1), 'reserved')
        again = RequestJournal(c.journal.path)
        self.addCleanup(again._con.close)
        again.migrate(None)
        with again._release_cond:
            self.assertGreater(again._next(), again._con.execute('SELECT MAX(ts) FROM door_claims').fetchone()[0])

    def test_departures_are_never_pushed_out(self):
        c = self.service()
        with c.journal._lock:
            for number in range(3000):
                c.journal.release_later('front', f'person-{number % 1500}')
            self.assertEqual(c.journal.pending_releases(), 1500)

    def test_cameras_without_a_view_of_departures_keep_no_claim(self):
        c = self.service()
        self.assertEqual(c.present(self.event())['state'], 'accepted')      # Frigate pictures
        self.assertEqual(c.journal.claims(), [])

    def test_who_waited_is_checked_again_when_requests_may_leave(self):
        c = self.asked_before()
        self.native.retry = Mock()
        self.assertEqual(c.ask_when_ready('front', 'alice', 'event-1'), 'request_journal_unavailable')
        self.assertIsNone(c.ask_when_ready('back', 'alice', 'event-2'))     # no door there
        self.native.retry.assert_not_called()
        c.restore_claims()
        c._resume_waiting()
        c._resume_waiting()
        self.native.retry.assert_called_once_with('front', 'alice', 'event-1')

    def finish_pairing(self):
        c, connection = self.integration, Mock()
        instance = c.config['instance_id']
        c._pairing = {'session': 's', 'deadline': time.time() + 60, 'receipt': 'r', 'certificate': 'x',
                      'options': {}, 'origin': ACCESS1['access1_url']}
        answer = {'state': 'approved', 'instance_id': instance, 'token': ACCESS1['access1_token']}
        with patch.object(pairing, 'exchange', return_value=answer), \
                patch('app.access1_transport.Transport', return_value=connection):
            self.assertEqual(pairing.finish(c), {'state': 'connected'})
        self.assertIs(c.transport, connection)

    def test_pairing_goes_into_service_like_start_up(self):
        c = self.asked_before()
        c.transport, c._worker, c._result_worker, c._security_worker = None, Mock(), Mock(), Mock()
        (self.root / 'access1-wizard-tls').mkdir()
        self.finish_pairing()
        self.assertEqual(self.native.on_release, c.journal.release_later)
        self.assertFalse(self.native.claim('front', 'alice', 'new'))
        self.assertEqual(c.not_ready(), 'door_list_unconfirmed')
        self.sync(self.front)
        self.assertIsNone(c.not_ready())
        self.native.present('front', [], AWAY_SECONDS)          # she left
        deadline = time.monotonic() + 5
        while c.journal.claims() and time.monotonic() < deadline:
            time.sleep(.05)
        self.assertEqual(c.journal.claims(), [])
        c.journal.claims = Mock(side_effect=AssertionError('read once per run'))
        self.finish_pairing()                                   # paired again
        self.assertTrue(c.requests_ready())
        self.assertEqual((c._worker.call_count, c._result_worker.call_count, c._security_worker.call_count), (1, 1, 1))


class SyncTests(Connector):
    def test_a_restart_waits_for_access1s_own_list(self):
        c = self.service()
        self.assertTrue(self.sync(self.front))
        again = Access1Integration(self.root, self.audit, gallery=self.gallery, processor=self.processor, options=dict(ACCESS1))
        self.addCleanup(again.journal._con.close)
        again.connect(Mock())
        again.claims_ready = True
        self.assertEqual((again.door_camera('front'), again.not_ready()), (False, 'door_list_unconfirmed'))
        again.transport.report_security.return_value = doors(self.front)
        self.assertTrue(again._report_security_once())
        self.assertTrue(again.door_camera('front'))
        again.transport.report_security.assert_called_once()        # it knows this Access1 takes the pool

    def test_the_next_exchange(self):
        c = self.service()
        report = c.transport.report_security
        report.return_value = doors(self.front)
        self.assertEqual((c._sync_round(), c.sync_mode), (SYNC_SECONDS, 'events'))
        self.assertEqual(SYNC_SECONDS, 21600)
        report.return_value = doors(self.front, events=False)   # its message did not arrive
        self.assertEqual((c._sync_round(), c.sync_mode), (10, 'polling'))
        for failure in (TimeoutError(), DoorListError('none')):
            report.side_effect = failure
            self.assertEqual([c._sync_round() for _ in range(7)], [2, 5, 15, 30, 60, 60, 60])
            self.assertEqual(c.door_camera('front'), type(failure) is TimeoutError)
            report.side_effect = None
            self.assertEqual(c._sync_round(), 10)

    def worker(self, hints, until):
        """The times of the real worker's exchanges, on a clock of its own, with `hints` at those times."""
        c, now, rounds, flag = self.service(), [0.0], [], [False]

        def wait(seconds):
            due = next((hint for hint in hints if now[0] < hint <= now[0] + seconds), None)
            if not flag[0]:
                now[0] = now[0] + seconds if due is None else due
                flag[0] = due is not None
            if now[0] > until:
                raise KeyboardInterrupt
            return flag[0]

        def sleep(seconds):
            flag[0] = flag[0] or any(now[0] < hint <= now[0] + seconds for hint in hints)
            now[0] += seconds

        def report(instance, secure, pool):
            if pool is not None:        # the first question asks whether Access1 takes it
                rounds.append(now[0])
            return doors(self.front)
        c.transport.report_security.side_effect = report
        c._security_changed = SimpleNamespace(wait=wait, is_set=lambda: flag[0], set=lambda: flag.__setitem__(0, True),
                                              clear=lambda: flag.__setitem__(0, False))
        clock = SimpleNamespace(monotonic=lambda: now[0], time=time.time, perf_counter=time.perf_counter, sleep=sleep)
        with patch.object(access1_module, 'time', clock), self.assertRaises(KeyboardInterrupt):
            c._security_worker()
        return rounds

    def test_nothing_is_sent_for_six_hours_without_a_change(self):
        self.assertEqual(self.worker([], 50000), [0, 21600, 43200])

    def test_a_change_is_fetched_at_once_and_a_flood_stays_within_access1s_limit(self):
        self.assertEqual(self.worker([1000], 20000), [0, 1000])
        base.Access1Tests.setUp(self)
        flood = self.worker([1000 + number / 10 for number in range(600)], 1100)
        self.assertEqual(flood[1], 1000)
        self.assertLessEqual(len(flood), 25)                    # Access1 takes 30 a minute

    def test_a_change_during_an_exchange_causes_one_more(self):
        c = self.service()

        def report(*args):
            c.sync_now()
            return doors(self.front)
        c.transport.report_security.side_effect = report
        c._security_changed.clear()
        c._sync_round()
        self.assertTrue(c._security_changed.is_set())

    def test_an_answer_for_the_old_connection_is_ignored(self):
        c = self.service()

        def report(*args):
            c.connect(Mock())
            return doors(self.front)
        c.transport.report_security.side_effect = report
        self.assertFalse(c._report_security_once())
        self.assertNotIn('front', c.door_names)
        self.assertFalse(c.doors_verified)

    def test_access1s_message_only_wakes_the_check(self):
        from fastapi.testclient import TestClient
        c = self.service()
        c.options = {'directory_token': 't' * 40}
        for standalone in (True, False):
            with patch('app.access1.edition.standalone', return_value=standalone), \
                    patch('app.access1_sightings.register'):
                client = TestClient(c.directory_app())
            c._security_changed.clear()
            self.assertEqual(client.post('/access1/v1/sync-needed').status_code, 401)
            self.assertFalse(c._security_changed.is_set())
            answer = client.post('/access1/v1/sync-needed', headers={'Authorization': 'Bearer ' + 't' * 40})
            self.assertEqual((answer.status_code, answer.content, answer.headers['cache-control']), (204, b'', 'no-store'))
            self.assertTrue(c._security_changed.is_set())
        c.transport.call.assert_not_called()
        c.transport.report_security.assert_not_called()

    def test_an_outdated_picture_of_access1_is_corrected(self):
        c = self.service()
        for number, (reason, wakes) in enumerate((('faceid_camera_unmapped', True), ('faceid_camera_reassigned', True),
                                                  ('faceid_disabled', True), ('faceid_repeat_suppressed', False))):
            c._security_changed.clear()
            c.transport.call.return_value = {'status': 'denied', 'reason': reason}
            c.present(dict(self.event(), event_id=str(number)))
            self.assertEqual(c._security_changed.is_set(), wakes)


class JournalTests(unittest.TestCase):
    setUp = fixture.JournalTests.setUp

    def test_a_restored_backup_never_undoes_what_happened_since(self):
        journal = self.journal
        journal.reserve('r', 'e', {}, camera='front', slug='alice', seconds=1)
        journal.reserve('there', 'e2', {}, camera='front', slug='bob', seconds=1)
        backup = self.root / 'backup.db'
        with closing(sqlite3.connect(backup)) as copy:
            journal._con.backup(copy)
        journal.update('r', 'accepted', {})
        journal.release('front', 'alice', time.time())
        merge_restored(backup, self.root / 'r.db')
        restored = RequestJournal(backup)
        restored.migrate(None)
        self.assertEqual((restored.state('r'), restored.claims()), ('accepted', [('front', 'bob')]))

    def test_a_backup_on_another_machine_keeps_its_claims(self):
        self.journal.reserve('r', 'e', {}, camera='front', slug='alice', seconds=1)
        self.journal._con.close()
        fresh = RequestJournal(self.root / 'fresh.db')
        fresh.migrate(None)
        fresh._con.close()
        merge_restored(self.root / 'r.db', self.root / 'fresh.db')
        self.assertEqual(RequestJournal(self.root / 'r.db').claims(), [('front', 'alice')])

    def legacy(self, *rows):
        with closing(sqlite3.connect(self.root / 'audit.db')) as con, con:
            con.execute('CREATE TABLE IF NOT EXISTS access1_attempts (request_id TEXT PRIMARY KEY, face_event_id TEXT NOT NULL, '
                        'ts REAL NOT NULL, state TEXT NOT NULL, payload TEXT, result TEXT)')
            con.executemany('INSERT INTO access1_attempts VALUES(?,?,?,?,?,NULL)', rows)
        return self.root / 'audit.db'

    @staticmethod
    def resolve(payload):
        person = {'p1': 'alice', 'p2': 'bob'}.get(payload['person_id'])
        return ('front', person) if payload['camera_id'] == 'c1' and person else None

    def test_the_people_of_7610_are_found_in_its_requests(self):
        now = time.time()

        def payload(person, camera='c1'):
            return json.dumps({'person_id': person, 'camera_id': camera})
        audit = self.legacy(('1', 'e1', now - 90000, 'accepted', payload('p1')), ('2', 'e2', now - 75, 'accepted', payload('p1')),
                            ('3', 'e3', now - 70, 'blocked', payload('p2')), ('4', 'e4', now - 60, 'accepted', payload('p9')),
                            ('5', 'e5', now - 50, 'accepted', payload('p1', 'gone')), ('6', 'e6', now - 40, 'accepted', 'broken'))
        journal = RequestJournal(self.root / 'j.db')
        self.assertEqual(journal.migrate(audit, resolve=self.resolve), 6)
        self.assertEqual(journal.claims(), [('front', 'alice')])
        journal.release('front', 'alice', time.time())
        for _ in range(2):                                      # ordinary restarts
            journal._con.close()
            journal = RequestJournal(self.root / 'j.db')
            journal.migrate(audit, resolve=self.resolve)
            self.assertEqual(journal.claims(), [])
        self.legacy(('7', 'e7', time.time(), 'accepted', payload('p2')))    # after a rollback to 7.6.10
        journal.migrate(audit, resolve=self.resolve)
        self.assertEqual(journal.claims(), [('front', 'bob')])

    def test_the_requests_of_a_rollback_to_7611_give_their_claims_back(self):
        self.journal.reserve('mine', 'e', {}, camera='front', slug='alice', seconds=1)
        self.journal.release('front', 'alice', time.time())
        time.sleep(.02)
        self.journal._con.execute("INSERT INTO access1_attempts VALUES('7611','e2',?,'accepted',NULL,NULL,'front','bob')", (time.time(),))
        self.journal._con.close()
        again = RequestJournal(self.root / 'r.db')
        again.migrate(None)
        self.assertEqual(again.claims(), [('front', 'bob')])

    def test_the_claims_of_7612_are_taken_as_they_are(self):
        self.journal.reserve('left', 'e', {}, camera='front', slug='alice', seconds=1)
        self.journal.reserve('there', 'e2', {}, camera='front', slug='bob', seconds=1)
        self.journal.release('front', 'alice', time.time())
        self.journal._con.execute("DELETE FROM meta WHERE key='reserved_ts'")       # 7.6.12 did not keep it
        self.journal._con.close()
        again = RequestJournal(self.root / 'r.db')
        again.migrate(None)
        self.assertEqual(again.claims(), [('front', 'bob')])

    def test_a_lost_or_damaged_journal_starts_anew_and_says_so(self):
        self.assertIsNone(self.journal.recovering())
        self.assertIsNone(RequestJournal(self.root / 'new.db').recovering())
        lost = RequestJournal(self.root / 'lost.db', expected=True)
        self.assertEqual(lost.recovering(), [])
        lost.recovered('front')
        lost.recovered('front')
        lost._con.close()
        self.assertEqual(RequestJournal(self.root / 'lost.db', expected=True).recovering(), ['front'])
        (self.root / 'bad.db').write_bytes(b'not a database' * 200)
        bad = RequestJournal(self.root / 'bad.db')
        self.assertEqual(bad.recovering(), [])
        self.assertTrue((self.root / DAMAGED_NAME).is_file())
        self.assertEqual(bad.reserve('r', 'e', {}, camera='front', slug='alice', seconds=1), 'reserved')


class JournalStartTests(Connector):
    def again(self):
        again = Access1Integration(self.root, self.audit, gallery=self.gallery, processor=self.processor)
        self.addCleanup(again.journal._con.close)
        return again

    def test_only_a_journal_that_was_there_can_be_lost(self):
        self.assertIsNone(self.integration.journal.recovering())            # a new installation
        self.integration.journal._con.close()
        second = self.again()
        self.assertIsNone(second.journal.recovering())                      # an ordinary restart
        second.journal._con.close()
        for file in self.root.glob(FILE_NAME + '*'):
            file.unlink()
        c = self.again()
        self.assertEqual(c.journal.recovering(), [])
        native = self.processor.stream_observations.native = NativeSource(Mock(), Mock(), pool=Mock())
        self.assertTrue(c.restore_claims())
        self.assertEqual(native.lost, set())

    def test_7610s_ids_lead_to_the_camera_and_the_person(self):
        self.integration.directory()
        owner = self.integration._request_owner()
        camera, person = self.integration.config['cameras']['front'], self.integration.person_id('alice')
        self.assertEqual(owner({'camera_id': camera, 'person_id': person}), ('front', 'alice'))
        self.assertIsNone(owner({'camera_id': camera, 'person_id': 'somebody'}))
        self.assertIsNone(owner({}))


class AtTheDoor(door.loop.DoorCamera, unittest.TestCase):
    """Restarts at a door with the real trigger, observer, decision and claims."""
    _door = door.DoorTests
    setUp, look, save = _door.setUp, _door.look, staticmethod(_door.save)
    ALICE, POSTER, GUARD = _door.ALICE, _door.POSTER, _door.GUARD
    DOWN = ('down', 100, True)                                  # Alice's place, a face nobody can name
    PORTRAIT = ('alice', 600, False)
    WHO = {'alice': 0, 'bob': 1, 'stranger': 2, 'down': 2}
    del _door

    def recognize(self, vector, limit):
        name = max(('alice', 'bob', 'stranger'), key=lambda who: vector[self.WHO[who]])
        return [(name, name.title(), .9 if name != 'stranger' else .2), ('other', 'Other', .1)]

    def restart(self, *claims, lost=None):
        self.left, self.over = [], []
        self.m.native.on_release = lambda *who: self.left.append(who)
        self.m.native.on_recovered = self.over.append
        self.m.native.restore_claims([('front', slug) for slug in claims], lost)


class RestartTests(AtTheDoor):
    def test_who_stands_there_is_not_asked_for_again(self):
        self.restart('alice')
        self.assertEqual(self.look(30, self.ALICE), [])
        self.assertEqual(self.left, [])
        self.look(3)
        self.assertEqual(self.left, [('front', 'alice')])
        self.assertEqual(self.look(3, self.ALICE), ['alice'])

    def test_who_looks_down_for_long_after_a_restart_is_still_there(self):
        for seconds in (4, 15, 60):
            with self.subTest(seconds=seconds):
                self.setUp()
                self.restart('alice')
                self.assertEqual(self.look(seconds, self.DOWN), [])
                self.assertEqual(self.look(10, self.ALICE), [])
                self.look(AWAY_SECONDS + 3)
                self.assertEqual(self.look(3, self.ALICE), ['alice'])

    def test_a_face_that_comes_and_goes_stays_the_same_visitor(self):
        self.restart('alice')
        self.look(12, self.DOWN, self.POSTER)
        for _ in range(3):
            self.look(6, self.POSTER)                           # lost for less than ten seconds
            self.look(3, self.DOWN, self.POSTER)
        self.assertEqual(self.look(5, self.ALICE, self.POSTER), [])
        self.look(AWAY_SECONDS + 1, self.POSTER)
        self.assertEqual(self.look(3, self.ALICE, self.POSTER), ['alice'])

    def test_the_own_portrait_never_holds_the_door_after_a_restart(self):
        self.restart('alice')
        self.look(AWAY_SECONDS + 2, self.PORTRAIT)
        for _ in range(2):
            self.assertEqual(self.look(3, self.ALICE, self.PORTRAIT), ['alice'])
            self.assertEqual(self.look(30, self.PORTRAIT), [])

    def test_a_poster_or_guard_holds_nobody_after_a_restart(self):
        for other in (self.POSTER, self.GUARD):
            with self.subTest(other=other[0]):
                self.setUp()
                self.restart('alice', 'bob')
                self.assertEqual(self.look(AWAY_SECONDS + 2, other), [])
                self.assertEqual(self.look(3, self.ALICE, other), ['alice'])

    def test_somebody_who_had_not_asked_asks_at_once(self):
        self.restart('alice')
        self.assertEqual(self.look(3, ('bob', 100, True)), ['bob'])

    def test_after_a_lost_journal_who_is_there_first_leaves_first(self):
        for first in (self.ALICE, self.DOWN):
            with self.subTest(first=first[0]):
                self.setUp()
                self.restart(lost=[])
                self.assertEqual(self.look(AWAY_SECONDS + 5, first, self.POSTER), [])
                self.assertEqual(self.over, ['front'])
                self.assertEqual(self.look(20, self.ALICE, self.POSTER), [])
                self.assertEqual(self.look(3, self.ALICE, self.POSTER, ('bob', 300, True)), ['bob'])    # nobody else is held
                self.look(AWAY_SECONDS + 1, self.POSTER)
                self.assertEqual(self.look(3, self.ALICE, self.POSTER), ['alice'])

    def test_nobody_is_refused_twice(self):
        flicker = ('stranger', 600, False)                      # a poster that is not found in every picture
        self.restart(lost=[])
        asked = []
        for visit in range(3):
            for _ in range(6):
                self.look(2, flicker, self.GUARD)
                self.look(4, self.GUARD)
            asked.append(self.look(3, self.ALICE, self.GUARD))
        self.assertEqual(asked[1:], [['alice'], ['alice']])

    def test_after_a_lost_journal_an_empty_door_is_open_at_once(self):
        self.restart(lost=[])
        self.look(3)
        self.assertEqual(self.over, ['front'])
        self.assertEqual(self.look(3, self.ALICE), ['alice'])

    def test_without_video_the_first_look_goes_on(self):
        self.restart(lost=[])
        self.look(2, self.ALICE)
        self.look(60, video=False)
        self.assertEqual(self.look(5, self.ALICE), [])
        self.assertEqual(self.over, [])


class ReassignedCameraTests(AtTheDoor):
    def assign(self, value):
        self.integration._bindings = {self.integration.config['cameras']['front']: value}

    def test_pictures_of_the_old_door_never_count_for_the_new_one(self):
        for pictures in (1, 2):
            with self.subTest(pictures=pictures):
                self.setUp()
                self.assign('door-a')
                self.assertEqual(self.look(pictures / 4, self.ALICE), [])
                session, = self.m.sessions.values()
                self.assign('door-b')
                self.assertEqual(self.look(.25, self.ALICE), [])
                self.assertEqual(session['st']['stream_samples'], 0)
                with patch.object(self.integration, 'enqueue', wraps=self.integration.enqueue) as enqueue:
                    self.assertEqual(self.look(3, self.ALICE), ['alice'])
                event = enqueue.call_args.args[0]
                self.assertEqual((event['assignment'][0], event['native']), ('door-b', True))

    def test_a_request_already_on_its_way_is_made_again_for_the_new_door(self):
        self.assign('door-a')
        self.assertEqual(self.look(1.5, self.ALICE), ['alice'])
        session, = self.m.sessions.values()
        event = dict(event_id=session['eid'], slug='alice', camera='front', stream_proof=session['st']['stream_proof'])
        self.assertEqual(self.m.evidence(event)[1], 'ok')
        self.assign('door-b')
        self.assertEqual(self.m.evidence(event), (None, 'camera_reassigned'))
        self.m.receipt(event, {'state': 'blocked', 'reason': 'camera_reassigned'})
        self.assertEqual(self.look(3, self.ALICE), ['alice'])

    def test_requests_that_had_to_wait_need_new_pictures(self):
        self.integration.claims_ready = False
        self.assertEqual(self.look(5, self.ALICE), [])
        self.assertFalse(self.m.native.claims.get('front'))
        self.integration.claims_ready = True
        self.integration._resume_waiting()
        self.assertEqual(self.look(.25, self.ALICE), [])        # counted from zero
        self.assertEqual(self.look(3, self.ALICE), ['alice'])


class HistoryTests(unittest.TestCase):
    def test_no_more_than_the_limit_waits_and_the_pictures_are_let_go(self):
        processor, jobs = EventProcessor.__new__(EventProcessor), []
        processor._records_executor = SimpleNamespace(submit=jobs.append)
        pictures, written = [], []
        for number in range(512):
            st = {'processing_lock': threading.Lock(), 'context_frame': np.zeros((16, 16, 3), np.uint8),
                  'best_recognized': {'alice': {'crop': np.zeros((16, 16, 3), np.uint8)}}}
            pictures += [weakref.ref(st['context_frame']), weakref.ref(st['best_recognized']['alice']['crop'])]
            processor._save_off_thread(st, lambda number=number: written.append(number))
        del st
        gc.collect()
        self.assertEqual(len(jobs), RECORDS_HARD_LIMIT)
        self.assertEqual(sum(ref() is not None for ref in pictures), 2 * RECORDS_HARD_LIMIT)
        self.assertEqual(written, list(range(RECORDS_HARD_LIMIT, 512)))     # the rows are not lost
        self.assertEqual(processor._records_counts['without_picture'], 512 - RECORDS_HARD_LIMIT)

    def test_every_picture_counts_until_it_is_written(self):
        writer = HistoryWriter(byte_limit=1 << 20, start=False)
        big = np.zeros((2048, 1024), np.uint8)
        self.assertEqual(writer.submit(Mock(), big, final=True), 'dropped')
        self.assertEqual(writer.submit(Mock(), big[:8, :8], final=True), 'dropped')     # keeps all of `big`
        self.assertEqual(writer.submit(Mock(), big[:8, :8].copy(), final=True), 'queued')
        self.assertEqual(writer.submit(Mock(), final=True), 'queued')                   # rows always
        self.assertEqual(writer.submit(Mock(), np.zeros(512, np.float32), final=True), 'queued')
        writer._take()
        self.assertEqual(writer._bytes, 64)                                             # being written
        self.assertEqual(writer.counts['dropped'], 2)

    def test_an_indexed_face_is_kept_without_its_picture(self):
        processor, calls = EventProcessor.__new__(EventProcessor), []
        processor.face_search = SimpleNamespace(record='record')
        processor._audit_later = lambda *a, **k: calls.append(a) or ('dropped' if len(a) == 4 else 'queued')
        processor._flush_face_samples('e', {'pending_face_samples': [('vector', 'crop')]})
        self.assertEqual(calls, [('record', 'e', 'vector', 'crop'), ('record', 'e', 'vector')])


class DeletionTests(unittest.TestCase):
    setUp = fixture.DeletionTests.setUp
    picture = np.zeros((8, 8, 3), np.uint8)

    def during(self, owner, name, work):
        """Delete alice while `work` is just before `owner.name`."""
        entered, resume, real = threading.Event(), threading.Event(), getattr(owner, name)

        def paused(*args, **kwargs):
            entered.set()
            resume.wait(5)
            return real(*args, **kwargs)
        with patch.object(owner, name, paused):
            worker = threading.Thread(target=work)
            worker.start()
            self.assertTrue(entered.wait(3))
            started = time.monotonic()
            self.assertEqual(self.store.delete_person_history('alice'), 1)
            self.assertLess(time.monotonic() - started, 2)
            resume.set()
            worker.join(5)
        self.assertEqual([path for path in self.root.rglob('*') if path.suffix in ('.jpg', '.tmp')], [])
        self.assertFalse(AuditStore(self.root / 'audit.db').event_exists('e1'))

    def test_a_picture_being_written_does_not_come_back(self):
        self.during(self.store, '_write_picture', lambda: self.store.save_evidence('e1', self.picture))

    def test_nor_does_a_clearer_one(self):
        self.store.save_evidence('e1', self.picture)
        self.during(self.store, '_write_picture', lambda: self.store.save_better_picture('e1', self.picture, time.time()))

    def test_nor_does_a_search_picture(self):
        search = FaceSearch(self.store, Mock(), Mock())
        vector = np.eye(1, 512, dtype=np.float32)[0]
        self.during(self.store, 'save_search_image', lambda: search.record('e1', vector, self.picture))

    def test_a_deletion_that_fails_leaves_ordinary_events(self):
        real = self.store._connection

        class Failing:
            def __enter__(self):
                self.context = real()
                self.con = self.context.__enter__()
                return self

            def execute(self, sql, *args):
                if sql.startswith('DELETE FROM events'):
                    raise sqlite3.OperationalError('disk I/O error')
                return self.con.execute(sql, *args)

            def __exit__(self, *error):
                return self.context.__exit__(*error)
        with patch.object(self.store, '_connection', Failing), self.assertRaises(sqlite3.OperationalError):
            self.store.delete_person_history('alice')
        self.assertTrue(self.store.event_exists('e1'))
        self.assertFalse(self.store.erased('e1'))
        self.assertIsNotNone(self.store.save_evidence('e1', self.picture))

    def test_a_crash_while_writing_leaves_no_picture_behind(self):
        unfinished = self.store.evidence_path('e1').with_name('x.1.tmp')
        unfinished.write_bytes(b'x')
        AuditStore(self.root / 'audit.db')
        self.assertFalse(unfinished.exists())


class BusyAudit(Mock):
    """A history that cannot answer until `answer` is set."""
    answer = None

    def local_was_finalized(self, event_id, timeout=None):
        if timeout != 0 or type(self).answer is None:
            raise sqlite3.OperationalError('database is locked')
        return type(self).answer


class FrigateHistoryTests(unittest.TestCase):
    _stream = stream.StreamTests
    setUp, face, trigger, frame = _stream.setUp, _stream.face, _stream.trigger, _stream.frame
    del _stream

    def locked(self):
        BusyAudit.answer = None
        self.p.audit = BusyAudit()

    def test_an_event_starts_when_the_history_answers(self):
        self.locked()
        self.assertIsNone(self.trigger())
        self.m.tick()
        self.assertFalse(self.m.sessions)                       # never taken as new because a read failed
        BusyAudit.answer = False
        self.m.tick()
        self.assertEqual(list(self.m.sessions), ['event-1'])
        self.assertFalse(self.m.unanswered)

    def test_a_known_event_never_starts(self):
        self.locked()
        self.trigger()
        BusyAudit.answer = True
        self.m.tick()
        self.assertFalse(self.m.sessions or self.m.unanswered)

    def test_an_end_an_outage_or_ten_seconds_stop_the_wait(self):
        self.locked()
        self.trigger()
        self.trigger(kind='end', end_time=time.time())
        self.assertEqual(self.m.unanswered['event-1']['kind'], 'end')       # only to be archived
        self.m.cancel_all('frigate_offline')
        self.assertFalse(self.m.unanswered)
        self.trigger('event-2')
        self.m.unanswered['event-2']['history_until'] = time.monotonic() - 1
        self.m.tick()
        self.assertFalse(self.m.unanswered or self.m.sessions)

    def test_a_snapshot_camera_does_not_wait_either(self):
        self.locked()
        self.m.configured = lambda camera: False
        self.assertIsNone(self.trigger())
        self.assertNotIn('event-1', self.p.events)
        self.p.audit.was_finalized.assert_not_called()


if __name__ == '__main__':
    unittest.main()
