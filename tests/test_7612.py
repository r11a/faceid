"""7.6.12: one camera never waits for another, requests are checked again right before they leave,
door claims last until a verified departure, and every store of the history has a real limit."""
import json
import sqlite3
import tarfile
import io
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

import numpy as np

import test_access1 as base
from door_pool import use_doors
from app.access1 import Access1Integration
from app.access1_journal import RequestJournal, merge_restored
from app.audit import AuditStore
from app.history_writer import HistoryWriter
from app.mqtt_listener import EventProcessor


class JournalTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.journal = RequestJournal(self.root / 'r.db')
        self.journal.migrate(None)

    def test_one_deadline_for_the_lock_and_the_database(self):
        self.journal._lock.acquire()
        threading.Timer(.3, self.journal._lock.release).start()
        holder = sqlite3.connect(self.root / 'r.db', timeout=0, isolation_level=None)
        holder.execute('BEGIN IMMEDIATE')
        try:
            started = time.monotonic()
            self.assertEqual(self.journal.reserve('r1', 'e1', {}, camera='front', slug='alice', seconds=.5), 'busy')
            self.assertLess(time.monotonic() - started, .8)       # 7.6.11: up to twice the deadline
        finally:
            holder.close()

    def test_the_lock_is_released_whatever_fails(self):
        real = self.journal._con

        class Failing:
            in_transaction = False

            def execute(self, sql, *args):
                if sql.startswith('PRAGMA busy_timeout'):
                    raise sqlite3.ProgrammingError('closed')
                return real.execute(sql, *args)
        self.journal._con = Failing()
        with self.assertRaises(sqlite3.ProgrammingError):
            self.journal.reserve('r1', 'e1', {}, camera='front', slug='alice', seconds=1)
        self.journal._con = real
        self.assertEqual(self.journal.reserve('r1', 'e1', {}, camera='front', slug='alice', seconds=1), 'reserved')

    def test_an_open_transaction_is_rolled_back(self):
        con = self.journal._con
        with self.assertRaises(RuntimeError):
            with self.journal._session(1) as session:
                session.execute('BEGIN IMMEDIATE')
                session.execute("INSERT INTO meta VALUES('x','1')")
                raise RuntimeError('boom')
        self.assertFalse(con.in_transaction)
        self.assertIsNone(con.execute("SELECT 1 FROM meta WHERE key='x'").fetchone())
        self.assertTrue(self.journal._lock.acquire(timeout=0))

    def test_claims_last_until_a_departure_and_survive_a_restart(self):
        self.journal.reserve('r1', 'e1', {}, camera='front', slug='alice', seconds=1)
        self.journal.reserve('r2', 'e2', {}, camera='front', slug='bob', seconds=1)
        self.journal.update('r2', 'blocked', {'reason': 'x'})       # never left: no claim
        again = RequestJournal(self.root / 'r.db')
        again.migrate(None)
        self.assertEqual(again.claims(), [('front', 'alice')])
        self.assertTrue(again.release('front', 'alice', time.time()))
        self.assertEqual(again.claims(), [])

    def test_a_departure_never_ends_a_newer_claim(self):
        departed = time.time()
        time.sleep(.01)
        self.journal.reserve('r1', 'e1', {}, camera='front', slug='alice', seconds=1)
        self.journal.release('front', 'alice', departed)
        self.assertEqual(self.journal.claims(), [('front', 'alice')])

    def test_departures_are_written_off_the_callers_thread(self):
        self.journal.reserve('r1', 'e1', {}, camera='front', slug='alice', seconds=1)
        self.journal._lock.acquire()                 # busy: the caller must not wait
        started = time.monotonic()
        self.journal.release_later('front', 'alice')
        self.assertLess(time.monotonic() - started, .1)
        self.journal._lock.release()
        deadline = time.monotonic() + 5
        while self.journal.claims() and time.monotonic() < deadline:
            time.sleep(.05)
        self.assertEqual(self.journal.claims(), [])

    def test_the_claims_of_7611_are_kept_once(self):
        path = self.root / 'old.db'
        con = sqlite3.connect(path)
        con.executescript("""CREATE TABLE access1_attempts (request_id TEXT PRIMARY KEY, face_event_id TEXT NOT NULL,
            ts REAL NOT NULL, state TEXT NOT NULL, payload TEXT, result TEXT, camera TEXT, slug TEXT);
            CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);""")
        con.execute("INSERT INTO meta VALUES('migrated', ?)", (json.dumps({'rows': 0, 'ts': time.time() - 300}),))
        con.execute("INSERT INTO access1_attempts VALUES('a','e1',?,'accepted',NULL,NULL,'front','alice')", (time.time() - 5,))
        con.execute("INSERT INTO access1_attempts VALUES('b','e2',?,'accepted',NULL,NULL,'front','bob')", (time.time() - 600,))
        con.commit(); con.close()
        journal = RequestJournal(path)
        journal.migrate(None)
        self.assertEqual(journal.claims(), [('front', 'bob'), ('front', 'alice')])     # 7.6.13: whatever their age
        journal.release('front', 'bob', time.time())
        journal.migrate(None)
        self.assertEqual(journal.claims(), [('front', 'alice')])        # once: an ended claim stays ended

    def test_rows_written_after_a_rollback_to_7610_are_copied(self):
        audit = self.root / 'audit.db'
        con = sqlite3.connect(audit)
        con.execute("CREATE TABLE access1_attempts (request_id TEXT PRIMARY KEY, face_event_id TEXT NOT NULL, "
                    "ts REAL NOT NULL, state TEXT NOT NULL, payload TEXT, result TEXT)")
        con.execute("INSERT INTO access1_attempts VALUES('old','e1',?,'accepted','{}',NULL)", (time.time() - 60,))
        con.commit()
        journal = RequestJournal(self.root / 'j.db')
        self.assertEqual(journal.migrate(audit), 1)
        time.sleep(.01)
        con.execute("INSERT INTO access1_attempts VALUES('later','e2',?,'pending','{}',NULL)", (time.time(),))
        con.commit(); con.close()
        again = RequestJournal(self.root / 'j.db')
        self.assertEqual(again.migrate(audit), 1)
        self.assertEqual(again.state('later'), 'unconfirmed')
        self.assertEqual(again.migrate(audit), 0)

    def test_a_restored_journal_keeps_the_requests_since_the_backup(self):
        self.journal.reserve('before', 'e1', {}, camera='front', slug='alice', seconds=1)
        backup = self.root / 'backup.db'
        with closing(sqlite3.connect(self.root / 'r.db')) as source, closing(sqlite3.connect(backup)) as copy:
            source.backup(copy)
        self.journal.reserve('since', 'e2', {}, camera='front', slug='bob', seconds=1)     # stays in the WAL
        merge_restored(backup, self.root / 'r.db')
        restored = RequestJournal(backup)
        self.assertEqual({r['request_id']: r['state'] for r in restored.recent()},
                         {'before': 'unconfirmed', 'since': 'unconfirmed'})
        self.assertEqual(sorted(restored.claims()), [('front', 'alice'), ('front', 'bob')])


class BackupTests(unittest.TestCase):
    def test_the_journal_is_backed_up_online_with_its_newest_rows(self):
        from app.backup_util import build_backup_gz
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            journal = RequestJournal(root / 'access1-requests.db')
            journal.migrate(None)
            journal.reserve('r1', 'e1', {}, camera='front', slug='alice', seconds=1)     # not checkpointed
            with tarfile.open(fileobj=io.BytesIO(build_backup_gz(root)), mode='r:gz') as tar:
                data = tar.extractfile('system/access1-requests.db').read()
            (root / 'copy.db').write_bytes(data)
            with closing(sqlite3.connect(root / 'copy.db')) as con:
                self.assertEqual(con.execute('SELECT request_id FROM access1_attempts').fetchall(), [('r1',)])

    def test_start_up_puts_a_restored_journal_in_place(self):
        from app.main import restore_audit
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            live = RequestJournal(root / 'access1-requests.db')
            live.migrate(None)
            live.reserve('since', 'e2', {}, camera='front', slug='bob', seconds=1)
            pending = RequestJournal(root / 'access1-requests.restore-pending')
            pending.migrate(None)
            pending.reserve('before', 'e1', {}, camera='front', slug='alice', seconds=1)
            pending._con.close(); live._con.close()
            restore_audit(root)
            self.assertFalse((root / 'access1-requests.restore-pending').exists())
            journal = RequestJournal(root / 'access1-requests.db')
            self.assertEqual(sorted(r['request_id'] for r in journal.recent()), ['before', 'since'])


    def test_a_damaged_restored_journal_never_replaces_the_working_one(self):
        from app.main import restore_audit
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            live = RequestJournal(root / 'access1-requests.db')
            live.migrate(None)
            live.reserve('kept', 'e1', {}, camera='front', slug='alice', seconds=1)
            live._con.close()
            (root / 'access1-requests.restore-pending').write_bytes(b'not a database' * 100)
            restore_audit(root)
            self.assertTrue((root / 'access1-requests.restore-rejected').is_file())
            self.assertEqual([r['request_id'] for r in RequestJournal(root / 'access1-requests.db').recent()], ['kept'])


class DeletionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = AuditStore(self.root / 'audit.db')
        self.store.start_event('e1', 'front', time.time())
        self.store.finalize('e1', 'recognized', person='alice', score=.9)
        self.store.save_evidence('e1', np.zeros((8, 8, 3), np.uint8))
        self.journal = RequestJournal(self.root / 'r.db')
        self.journal.migrate(None)
        self.journal.reserve('r1', 'e1', {}, camera='front', slug='alice', seconds=1)
        self.store.request_journal = self.journal

    def test_a_busy_journal_leaves_the_rest_for_later(self):
        real = self.journal.delete_events
        self.journal.delete_events = Mock(side_effect=RuntimeError('request journal busy'))
        self.assertEqual(self.store.delete_person_history('alice'), 1)
        self.assertFalse(self.store.event_exists('e1'))
        self.assertFalse(self.store.evidence_path('e1').exists())
        self.assertEqual(len(self.journal.recent()), 1)
        self.journal.delete_events = real
        self.assertEqual(self.store.resume_deletions(), 1)
        self.assertEqual(self.journal.recent(), [])
        self.assertEqual(self.store.resume_deletions(), 0)

    def test_the_rest_resumes_after_a_restart(self):
        self.journal.delete_events = Mock(side_effect=RuntimeError('request journal busy'))
        self.store.delete_person_history('alice')
        again = AuditStore(self.root / 'audit.db')
        self.assertTrue(again.erased('e1'))
        again.request_journal = RequestJournal(self.root / 'r.db')
        again.request_journal.migrate(None)
        self.assertEqual(again.resume_deletions(), 1)
        self.assertEqual(again.request_journal.recent(), [])

    def test_late_writes_cannot_bring_erased_history_back(self):
        self.store.delete_person_history('alice')
        self.store.observation('e1', 1, 'recognized', person='alice')
        self.assertIsNone(self.store.save_evidence('e1', np.zeros((8, 8, 3), np.uint8)))
        self.store.start_event('e1', 'front', time.time())
        self.assertFalse(self.store.event_exists('e1'))
        self.assertFalse(self.store.evidence_path('e1').exists())
        with closing(sqlite3.connect(self.root / 'audit.db')) as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM observations WHERE event_id='e1'").fetchone()[0], 0)


class HistoryLimitTests(unittest.TestCase):
    def test_final_writes_have_a_limit_and_a_loss_is_counted(self):
        writer = HistoryWriter(final_limit=2, start=False)
        self.assertEqual([writer.submit(lambda: None, final=True) for _ in range(3)], ['queued', 'queued', 'lost'])
        self.assertEqual(writer.status()['lost'], 1)

    def test_pictures_have_a_byte_limit_but_rows_are_kept(self):
        writer = HistoryWriter(byte_limit=1000, start=False)
        picture = np.zeros((20, 20, 3), np.uint8)       # 1200 bytes
        self.assertEqual(writer.submit(lambda image: None, picture), 'dropped')
        self.assertEqual(writer.submit(lambda: None, final=True), 'queued')
        self.assertEqual(writer.status()['dropped'], 1)

    def test_queued_bytes_are_given_back_when_written(self):
        writer = HistoryWriter(byte_limit=2000)
        self.addCleanup(writer.shutdown)
        picture = np.zeros((20, 20, 3), np.uint8)
        for _ in range(3):
            self.assertEqual(writer.submit(lambda image: None, picture), 'queued')
            self.assertTrue(writer.flush(5))
        self.assertEqual(writer.status()['waiting_mb'], 0.0)

    def test_a_recognition_beyond_the_hard_limit_keeps_its_rows_without_its_picture(self):
        import app.mqtt_listener as listener
        processor = EventProcessor.__new__(EventProcessor)
        processor._records_pending = listener.RECORDS_HARD_LIMIT
        st = {'processing_lock': threading.Lock()}
        gate = threading.Event()
        processor._save_off_thread(st, gate.set)
        self.assertTrue(gate.wait(5))
        self.assertTrue(st['records_without_picture'])
        self.assertEqual(processor.history_status()['records']['without_picture'], 1)

    def test_the_picture_of_a_held_recognition_is_written_before_the_events_lock(self):
        processor = EventProcessor.__new__(EventProcessor)
        lock = threading.Lock()
        seen = []
        st = {'processing_lock': lock, 'held_records': lambda: None,
              'records_picture': lambda: seen.append(lock.locked())}
        done = threading.Event()
        processor._save_off_thread(st, done.set)
        self.assertTrue(done.wait(5))
        self.assertEqual(seen, [False])


class DoorListTests(unittest.TestCase):
    setUp = base.Access1Tests.setUp
    ready = base.Access1Tests.ready

    def test_the_list_worker_survives_a_failed_round(self):
        rounds = []
        self.integration.transport = Mock()

        def failing():
            rounds.append(1)
            raise OSError('disk')
        self.integration._report_security_once = failing
        self.integration._security_changed.wait = Mock(side_effect=[False, KeyboardInterrupt])
        with self.assertRaises(KeyboardInterrupt):
            self.integration._security_worker()
        self.assertEqual(len(rounds), 2)


class RequestTests(unittest.TestCase):
    setUp = base.Access1Tests.setUp
    event = base.Access1Tests.event
    ready = base.Access1Tests.ready

    def stream_event(self):
        event = self.event()
        event.update(evidence_source='bounded_local_stream', _snapshot_guard=None)
        return event

    def test_a_stream_request_is_checked_again_right_before_it_leaves(self):
        self.ready()
        manager = self.processor.stream_observations
        manager.evidence.side_effect = [(5, 'ok'), (5, 'ok'), (None, 'session_inactive')]
        result = self.integration.present(self.stream_event())
        self.assertEqual((result['state'], result['reason']), ('blocked', 'session_inactive'))
        self.integration.transport.call.assert_not_called()
        self.assertEqual(self.integration.journal.recent()[0]['state'], 'blocked')
        self.assertEqual(self.integration.journal.claims(), [])

    def test_a_door_taken_away_while_waiting_stops_the_request(self):
        self.ready()
        manager = self.processor.stream_observations
        manager.evidence.return_value = (5, 'ok')
        real = self.integration.journal.reserve

        def reserve(*args, **kwargs):
            use_doors(self.integration)
            return real(*args, **kwargs)
        self.integration.journal.reserve = reserve
        result = self.integration.present(self.stream_event())
        self.assertEqual((result['state'], result['reason']), ('blocked', 'mapping_or_camera_changed'))
        self.integration.transport.call.assert_not_called()

    def test_a_stream_request_leaves_when_nothing_changed(self):
        self.ready()
        self.processor.stream_observations.evidence.return_value = (5, 'ok')
        result = self.integration.present(self.stream_event())
        self.assertEqual(result['state'], 'accepted')
        self.assertEqual(self.integration.journal.claims(), [('front', 'alice')])

    def test_requests_wait_until_the_claims_are_back(self):
        self.ready()
        self.integration.claims_ready = False
        result = self.integration.present(self.event())
        self.assertEqual((result['state'], result['reason']), ('blocked', 'request_journal_unavailable'))
        self.integration.transport.call.assert_not_called()

    def test_claims_that_cannot_be_read_keep_requests_waiting(self):
        native = Mock()
        self.processor.stream_observations.native = native
        self.integration.claims_ready = False                # as start() leaves it
        self.integration.journal.claims = Mock(side_effect=RuntimeError('request journal busy'))
        self.assertFalse(self.integration.restore_claims())
        self.assertFalse(self.integration.claims_ready)
        self.integration.journal.claims = Mock(return_value=[('front', 'alice')])
        self.assertTrue(self.integration.restore_claims())
        native.restore_claims.assert_called_with([('front', 'alice')])
        self.assertEqual(native.on_release, self.integration.journal.release_later)


class NativeReleaseTests(unittest.TestCase):
    def test_a_verified_departure_reaches_the_journal(self):
        from app.native_source import AWAY_SECONDS, NativeSource
        source = NativeSource(Mock(), Mock(), pool=Mock(), clock=lambda: 100.0, wall=lambda: 1000.0)
        released = []
        source.on_release = lambda camera, slug: released.append((camera, slug))
        source.restore_claims([('front', 'alice')])
        source.present('front', [('alice', None)], 1.0)
        self.assertEqual(released, [])                    # still there
        source.present('front', [], AWAY_SECONDS)
        self.assertEqual(released, [('front', 'alice')])


class CameraIsolationTests(unittest.TestCase):
    def test_a_slow_camera_never_holds_up_another(self):
        from app.stream_observation import StreamObservations
        observations = StreamObservations.__new__(StreamObservations)
        observations._camera_locks, observations._camera_locks_lock = {}, threading.Lock()
        observations.processor = Mock()
        slow, entered = threading.Event(), []

        def handle(sight):
            entered.append(sight['camera'])
            if sight['camera'] == 'slow':
                slow.wait(5)
        observations._sighting = handle
        worker = threading.Thread(target=observations.sighting, args=({'camera': 'slow', 'id': 'a'},))
        worker.start()
        started = time.monotonic()
        observations.sighting({'camera': 'fast', 'id': 'b'})
        self.assertLess(time.monotonic() - started, .5)
        slow.set(); worker.join(5)
        self.assertEqual(sorted(entered), ['fast', 'slow'])

    def test_a_frigate_event_never_waits_for_the_history(self):
        from app import event_sources
        from app.stream_observation import StreamObservations
        observations = StreamObservations.__new__(StreamObservations)
        observations.processor = Mock()
        observations.processor._handled = []
        observations.seen, observations.history_unanswered, observations._history_warned = [], 0, None
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        audit = observations.processor.audit = AuditStore(Path(temp.name) / 'audit.db')
        with patch.object(AuditStore, 'local_was_finalized', return_value=False) as lookup, \
                patch.object(AuditStore, 'was_finalized') as locked:
            self.assertFalse(observations._was_finalized({'source': event_sources.FRIGATE, 'kind': 'new'}, 'f1'))
        self.assertEqual(lookup.call_args.kwargs, {'timeout': 0})        # 7.6.13; one second in 7.6.12
        locked.assert_not_called()


if __name__ == '__main__':
    unittest.main()
