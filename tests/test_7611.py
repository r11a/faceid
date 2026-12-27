"""7.6.11: the history never stops a door check; requests have their own journal."""
import json
import sqlite3
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock

import numpy as np

import test_access1 as base
from app.access1 import Access1Integration
from app.access1_journal import RequestJournal
from app.audit import AuditStore
from app.history_writer import HistoryWriter
from app.mqtt_listener import EventProcessor


def hold_exclusive(path):
    """Another connection that holds the history database exclusively (readers wait too)."""
    con = sqlite3.connect(path, timeout=0, isolation_level=None)
    con.execute("PRAGMA locking_mode=EXCLUSIVE")
    con.execute("BEGIN EXCLUSIVE")
    con.execute("CREATE TABLE IF NOT EXISTS held(x)")
    return con


class HistoryWriterTests(unittest.TestCase):
    def setUp(self):
        self.writer = HistoryWriter(limit=2)
        self.addCleanup(self.writer.shutdown)

    def test_jobs_run_in_order_and_the_caller_never_waits(self):
        gate, order = threading.Event(), []
        self.writer.submit(lambda: (gate.wait(5), order.append(1)))
        started = time.monotonic()
        for value in (2, 3, 4, 5):
            self.writer.submit(order.append, value, final=True)
        self.assertLess(time.monotonic() - started, .1)
        gate.set()
        self.assertTrue(self.writer.flush(5))
        self.assertEqual(order, [1, 2, 3, 4, 5])

    def test_full_queue_drops_intermediate_writes_but_never_final_ones(self):
        gate, order = threading.Event(), []
        self.writer.submit(lambda: gate.wait(5))
        time.sleep(.05)                                   # the first job is running
        results = [self.writer.submit(order.append, n) for n in (1, 2, 3)]
        results.append(self.writer.submit(order.append, 'final', final=True))
        self.assertEqual(results, ['queued', 'queued', 'dropped', 'queued'])
        gate.set()
        self.writer.flush(5)
        self.assertEqual(order, [1, 2, 'final'])
        self.assertEqual(self.writer.status()['dropped'], 1)

    def test_a_newer_write_with_the_same_key_replaces_the_waiting_one(self):
        gate, order = threading.Event(), []
        self.writer.submit(lambda: gate.wait(5))
        time.sleep(.05)
        self.writer.submit(order.append, 'old', key=('liveness', 'e1'))
        self.assertEqual(self.writer.submit(order.append, 'new', key=('liveness', 'e1')), 'merged')
        gate.set()
        self.writer.flush(5)
        self.assertEqual(order, ['new'])

    def test_a_locked_database_is_retried_in_order(self):
        attempts, order = [], []

        def locked_twice():
            attempts.append(1)
            if len(attempts) < 3:
                raise sqlite3.OperationalError('database is locked')
            order.append('written')
        self.writer.submit(locked_twice, final=True)
        self.writer.submit(order.append, 'next', final=True)
        self.assertTrue(self.writer.flush(10))
        self.assertEqual(order, ['written', 'next'])
        self.assertEqual(self.writer.status()['retried'], 2)

    def test_a_write_still_locked_after_the_budget_counts_as_failed(self):
        writer = HistoryWriter(retry_budget=.3)
        self.addCleanup(writer.shutdown)

        def locked():
            raise sqlite3.OperationalError('database is locked')
        writer.submit(locked, final=True)
        writer.flush(5)
        self.assertEqual(writer.status()['failed'], 1)

    def test_after_shutdown_the_caller_writes_in_place(self):
        self.writer.shutdown()
        self.assertEqual(self.writer.submit(lambda: None), 'closed')
        self.assertTrue(self.writer.flush(.01))


class RequestJournalTests(unittest.TestCase):
    def test_visit_attempts_include_older_results_without_blocking_requests(self):
        journal = RequestJournal(self.root / "door.db")
        self.addCleanup(journal._con.close)
        journal._con.executemany(
            "INSERT INTO access1_attempts(request_id,face_event_id,ts,state,payload) VALUES (?,?,?,?,?)",
            [(str(i), f"e{i}", i, "relay_activated" if i == 0 else "denied", "private") for i in range(105)])
        self.assertNotIn("e0", [row["face_event_id"] for row in journal.recent()])
        with journal._lock:
            found = journal.visit_attempts(["e0", "e104", "missing"])
        self.assertEqual([(r["face_event_id"], r["state"]) for r in found],
                         [("e104", "denied"), ("e0", "relay_activated")])
        self.assertNotIn("payload", found[0])
        self.assertEqual(journal.visit_attempts([]), [])

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def legacy(self, rows, *, payload=True):
        path = self.root / 'audit.db'
        with closing(sqlite3.connect(path)) as con, con:
            if payload:
                con.execute('CREATE TABLE access1_attempts(request_id TEXT PRIMARY KEY,face_event_id TEXT,'
                            'ts REAL,state TEXT,payload TEXT,result TEXT)')
                con.executemany('INSERT INTO access1_attempts VALUES(?,?,?,?,?,?)', rows)
            else:
                con.execute('CREATE TABLE access1_attempts(request_id TEXT,face_event_id TEXT,user_id TEXT,ts REAL,state TEXT)')
                con.executemany('INSERT INTO access1_attempts VALUES(?,?,?,?,?)', rows)
        return path

    def test_reserve_once_then_duplicate(self):
        journal = RequestJournal(self.root / 'r.db')
        journal.migrate(None)
        args = ('r1', 'e1', {'a': 1})
        self.assertEqual(journal.reserve(*args, camera='front', slug='alice', seconds=1), 'reserved')
        self.assertEqual(journal.reserve(*args, camera='front', slug='alice', seconds=1), 'duplicate')

    def test_another_process_holding_the_journal_gives_busy_within_the_deadline(self):
        path = self.root / 'r.db'
        journal = RequestJournal(path)
        journal.migrate(None)
        holder = sqlite3.connect(path, timeout=0, isolation_level=None)
        holder.execute('BEGIN IMMEDIATE')
        try:
            started = time.monotonic()
            self.assertEqual(journal.reserve('r1', 'e1', {}, camera='c', slug='s', seconds=.2), 'busy')
            self.assertLess(time.monotonic() - started, 1.5)
        finally:
            holder.execute('ROLLBACK')
            holder.close()
        self.assertEqual(journal.reserve('r1', 'e1', {}, camera='c', slug='s', seconds=.2), 'reserved')

    def test_migration_copies_once_and_never_leaves_a_request_pending(self):
        audit = self.legacy([('r1', 'e1', 1.0, 'pending', '{}', None), ('r2', 'e2', 2.0, 'accepted', '{}', '{}')])
        journal = RequestJournal(self.root / 'r.db')
        self.assertEqual(journal.migrate(audit), 2)
        self.assertEqual(journal.migrate(audit), 0)        # idempotent
        states = {row['request_id']: row['state'] for row in journal.recent()}
        self.assertEqual(states, {'r1': 'unconfirmed', 'r2': 'accepted'})
        with closing(sqlite3.connect(audit)) as con:       # 7.6.10's rows stay for a rollback
            self.assertEqual(con.execute('SELECT COUNT(*) FROM access1_attempts').fetchone()[0], 2)

    def test_an_interrupted_migration_is_repeated_whole(self):
        audit = self.legacy([('r1', 'e1', 1.0, 'accepted', '{}', None)])
        journal = RequestJournal(self.root / 'r.db')
        with unittest.mock.patch('app.access1_journal.json.dumps', side_effect=RuntimeError('power cut')):
            with self.assertRaises(RuntimeError):
                journal.migrate(audit)
        self.assertFalse(journal.ready)
        self.assertEqual(journal.recent(), [])
        self.assertEqual(journal.migrate(audit), 1)
        self.assertTrue(journal.ready)

    def test_the_oldest_schema_is_kept_as_history_only(self):
        audit = self.legacy([('old', 'event', 'user', 1.0, 'pending')], payload=False)
        journal = RequestJournal(self.root / 'r.db')
        journal.migrate(audit)
        row = journal.recent()[0]
        self.assertEqual(row['state'], 'historical')
        self.assertEqual(json.loads(row['result'])['user_id'], 'user')

    def test_a_pending_request_at_start_up_becomes_unconfirmed(self):
        path = self.root / 'r.db'
        journal = RequestJournal(path)
        journal.migrate(None)
        journal.reserve('r1', 'e1', {}, camera='c', slug='s', seconds=1)
        self.assertEqual(RequestJournal(path).state('r1'), 'unconfirmed')

    def test_recent_claims_are_the_requests_that_left(self):
        journal = RequestJournal(self.root / 'r.db')
        journal.migrate(None)
        journal.reserve('r1', 'e1', {}, camera='front', slug='alice', seconds=1)
        journal.reserve('r2', 'e2', {}, camera='front', slug='bob', seconds=1)
        journal.update('r2', 'blocked', {'reason': 'x'})
        self.assertEqual(journal.claims(), [('front', 'alice')])     # 7.6.12: kept until a departure


class DoorRequestWithBusyHistoryTests(unittest.TestCase):
    setUp = base.Access1Tests.setUp
    event = base.Access1Tests.event
    ready = base.Access1Tests.ready

    def test_a_locked_history_no_longer_stops_the_door_request(self):
        self.ready()
        holder = hold_exclusive(self.root / 'audit.db')
        try:
            started = time.monotonic()
            result = self.integration.present(self.event())
            self.assertLess(time.monotonic() - started, 1.0)
        finally:
            holder.close()
        self.assertEqual(result['state'], 'accepted')
        self.assertEqual([c.args[0] for c in self.integration.transport.call.call_args_list], ['POST'])

    def test_the_journal_is_a_separate_file(self):
        self.ready()
        self.integration.present(self.event())
        self.assertEqual(self.integration.journal.recent()[0]['state'], 'accepted')
        self.assertTrue((self.root / 'access1-requests.db').is_file())

    def test_an_unready_journal_sends_nothing(self):
        self.ready()
        self.integration.journal.ready = False
        self.integration.journal.migrate = Mock(side_effect=RuntimeError('busy'))
        result = self.integration.present(self.event())
        self.assertEqual((result['state'], result['reason']), ('blocked', 'request_journal_unavailable'))
        self.integration.transport.call.assert_not_called()

    def test_a_busy_journal_sends_nothing(self):
        self.ready()
        self.integration.journal.reserve = Mock(return_value='busy')
        result = self.integration.present(self.event())
        self.assertEqual((result['state'], result['reason']), ('blocked', 'database_busy'))
        self.integration.transport.call.assert_not_called()

    def test_restart_restores_who_already_asked(self):
        self.ready()
        self.integration.present(dict(self.event(), native=True))
        native = Mock()
        self.processor.stream_observations.native = native
        again = Access1Integration(self.root, self.audit, gallery=self.gallery, processor=self.processor)
        self.addCleanup(again.journal._con.close)
        again.restore_claims()
        native.restore_claims.assert_called_once_with([('front', 'alice')])

    def test_a_persons_deleted_history_takes_their_requests(self):
        self.ready()
        self.integration.present(self.event())
        self.integration.journal.delete_events(['frigate-event'])
        self.assertEqual(self.integration.journal.recent(), [])


class RestoredClaimTests(unittest.TestCase):
    def test_a_restored_claim_holds_until_the_person_was_away(self):
        from app.native_source import AWAY_SECONDS, NativeSource
        clock = [100.0]
        source = NativeSource(Mock(), Mock(), pool=Mock(), clock=lambda: clock[0], wall=lambda: 1000.0)
        source.restore_claims([('front', 'alice'), (None, 'x')])
        self.assertFalse(source.claim('front', 'alice', 'native-front-1'))    # still standing there
        source.present('front', [('alice', None)], 1.0)
        self.assertFalse(source.claim('front', 'alice', 'native-front-2'))
        source.present('front', [], AWAY_SECONDS)                              # away for 10 s
        self.assertTrue(source.claim('front', 'alice', 'native-front-3'))
        self.assertEqual(list(source.claims), ['front'])


class AuditStoreTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = AuditStore(Path(temp.name) / 'audit.db')

    def test_a_late_provisional_picture_never_replaces_the_final_one(self):
        final = np.full((20, 20, 3), 200, np.uint8)
        late = np.zeros((20, 20, 3), np.uint8)
        self.assertIsNotNone(self.store.save_evidence('e1', late, provisional=True))
        self.store.save_evidence('e1', final)
        self.assertIsNone(self.store.save_evidence('e1', late, provisional=True))
        import cv2
        saved = cv2.imread(str(self.store.evidence_path('e1')))
        self.assertGreater(saved.mean(), 150)

    def test_follow_up_writes_go_to_the_writer(self):
        deferred = []
        self.store.defer = lambda fn, *args, key=None, **kwargs: deferred.append(key)
        self.store.save_evidence('faceid-1', np.zeros((8, 8, 3), np.uint8))
        self.assertEqual(deferred, [('touch', 'faceid-1')])

    def test_wal_is_set_once(self):
        with self.store._connection() as con:
            self.assertEqual(con.execute('PRAGMA journal_mode').fetchone()[0], 'wal')
        self.assertTrue(self.store._wal_ready)


class WakeUpWithBusyHistoryTests(unittest.TestCase):
    class BusyAudit:
        def was_finalized(self, eid):
            raise sqlite3.OperationalError('database is locked')

        def local_was_finalized(self, eid, timeout=0.25):
            raise sqlite3.OperationalError('database is locked')

    def observer(self):
        from app.stream_observation import StreamObservations
        processor = Mock()
        processor._handled = []
        processor.audit = self.BusyAudit()
        observations = StreamObservations.__new__(StreamObservations)
        observations.processor, observations.seen = processor, []
        observations.history_unanswered, observations._history_warned = 0, None
        observations._history_timing = lambda *a: None
        return observations

    def test_a_fresh_local_wake_up_counts_as_new(self):
        from app import event_sources
        observer = self.observer()
        sight = {'source': event_sources.NATIVE, 'local_arrival': 1.0, 'kind': 'new', 'fresh': True, 'camera': 'c'}
        self.assertFalse(observer._was_finalized(sight, 'native-c-1'))
        self.assertEqual(observer.history_unanswered, 1)

    def test_anything_else_is_skipped_never_replayed(self):
        from app import event_sources
        observer = self.observer()
        for sight in ({'source': event_sources.NATIVE, 'local_arrival': 1.0, 'kind': 'update', 'fresh': True},
                      {'source': event_sources.NATIVE, 'local_arrival': 1.0, 'kind': 'new'}):
                self.assertTrue(observer._was_finalized(sight, 'event-1'))
        # 7.6.13: a Frigate event is not known yet; it is asked again, never taken as new.
        self.assertIsNone(observer._was_finalized({'source': event_sources.FRIGATE, 'kind': 'new', 'fresh': True}, 'event-1'))


class RecordsDoNotWaitTests(unittest.TestCase):
    def test_a_held_recognition_is_saved_without_waiting_for_the_queue(self):
        processor = EventProcessor.__new__(EventProcessor)
        processor.audit_async = True
        gate, order = threading.Event(), []
        processor._audit_later(lambda: gate.wait(5))
        st = {'held_records': lambda: order.append('records')}
        started = time.monotonic()
        processor._write_held_records('e1', st)
        self.assertLess(time.monotonic() - started, .5)
        self.assertEqual(order, ['records'])
        gate.set()
        processor._audit_executor.shutdown()

    def test_clearer_pictures_are_skipped_when_saves_pile_up(self):
        import app.mqtt_listener as listener
        processor = EventProcessor.__new__(EventProcessor)
        processor._records_pending = listener.RECORDS_LIMIT
        processor._save_off_thread({'processing_lock': threading.Lock()}, lambda: None, optional=True)
        self.assertEqual(processor.history_status()['records']['skipped'], 1)


class WebWhileHistoryBusyTests(unittest.TestCase):
    class LockedAudit:
        def pending_jobs(self):
            raise sqlite3.OperationalError('database is locked')

        def event_detail(self, event_id):
            raise sqlite3.OperationalError('database is locked')

    def client(self):
        import queue
        from types import SimpleNamespace
        from fastapi.testclient import TestClient
        from app.webui import build_app
        from tests.test_webui_clip import FakeGallery
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        frigate = SimpleNamespace(configured=False, secure_mode=False, username='', verify_tls=False)
        processor = SimpleNamespace(audit=self.LockedAudit(), queue=queue.Queue(), events={}, frigate=frigate)
        app = build_app({"faceid": {}}, SimpleNamespace(), FakeGallery(), processor, Path(temp.name),
                        Path(__file__).parents[1] / "static")
        return TestClient(app, raise_server_exceptions=False)

    def test_health_keeps_answering_and_says_the_history_is_busy(self):
        response = self.client().get("/api/health")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["history"]["database"], "busy")
        self.assertIsNone(response.json()["pending_jobs"])

    def test_other_pages_say_try_again(self):
        response = self.client().get("/api/activity/e1/clip/status")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json(), {"detail": "history_busy"})
        self.assertEqual(response.headers["retry-after"], "2")


class LoopsSurviveTests(unittest.TestCase):
    def test_a_failed_round_does_not_stop_the_loop(self):
        processor = EventProcessor.__new__(EventProcessor)
        rounds = []

        def step():
            rounds.append(1)
            raise sqlite3.OperationalError('database is locked')
        for _ in range(3):
            processor._keep_running("Job dispatcher", step)      # never raises
        self.assertEqual(len(rounds), 3)


if __name__ == '__main__':
    unittest.main()
