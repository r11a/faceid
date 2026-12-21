"""7.2.1: a slow database no longer stalls stream sessions or the Access1 request (capture 58),
and captures carry the hardware report, model checksums and the FaceID watcher's reader."""
import sqlite3
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from app import recognition_capture as capture_module
from app.live_frames import LiveFramePool, LiveFrameReader
import tests.test_access1 as access1_base
import tests.test_claude_reader_diagnostics as reader_base
import tests.test_stream_observation as stream_base


class StreamStartOutsideLockTests(unittest.TestCase):
    setUp = stream_base.StreamTests.setUp
    face = stream_base.StreamTests.face
    trigger = stream_base.StreamTests.trigger

    def test_history_row_is_written_with_the_stream_lock_free(self):
        seen = []

        def start_event(eid, camera, start_ts):
            free = []

            def probe_lock():
                got = self.m.lock.acquire(timeout=0.5)
                free.append(got)
                if got:
                    self.m.lock.release()
            probe = threading.Thread(target=probe_lock)
            probe.start(); probe.join()
            seen.append((eid, camera, free[0], eid in self.m.sessions))

        self.p.audit = Mock(start_event=Mock(side_effect=start_event))
        session = self.trigger()
        self.assertIsNotNone(session)
        # Written once, outside the lock, before the session can be found (and finished).
        self.assertEqual(seen, [('event-1', 'front', True, False)])

    def test_other_event_states_still_write_their_row_themselves(self):
        self.p.audit = Mock()
        self.p._new_event_state('plain', 'front')
        self.p.audit.start_event.assert_called_once()
        self.p.audit.start_event.reset_mock()
        self.p._new_event_state('deferred', 'front', record=False)
        self.p.audit.start_event.assert_not_called()


class Access1DatabaseBusyTests(unittest.TestCase):
    setUp = access1_base.Access1Tests.setUp
    event = access1_base.Access1Tests.event
    ready = access1_base.Access1Tests.ready

    def test_a_held_write_lock_ends_the_request_within_the_evidence_window(self):
        self.ready()
        # 7.6.11: the request is reserved in its own journal; another process holding it is the case.
        holder = sqlite3.connect(self.integration.journal.path, isolation_level=None)
        self.addCleanup(holder.close)
        holder.execute('BEGIN IMMEDIATE')
        started = time.monotonic()
        event = self.event()
        event['evidence_ts'] = time.time() - 9.7      # about 0.3 s of validity left
        result = self.integration.present(event)
        elapsed = time.monotonic() - started
        holder.execute('ROLLBACK')
        self.assertEqual((result['state'], result['reason']), ('blocked', 'database_busy'))
        self.assertLess(elapsed, 2.0)
        self.integration.transport.call.assert_not_called()

    def test_a_free_database_is_unchanged(self):
        self.ready()
        self.assertEqual(self.integration.present(self.event())['state'], 'accepted')


class CaptureWatcherReaderTests(unittest.TestCase):
    setUp = reader_base.CaptureReaderTests.setUp
    tick = reader_base.CaptureReaderTests.tick

    def test_a_faceid_watcher_reader_is_sampled_with_its_drift_rate(self):
        # Camera 2's case: no Frigate pool reader, only FaceID's own wake-up watcher.
        with patch.object(LiveFrameReader, 'start'):
            self.processor.frigate.live_frames = LiveFramePool()
        self.processor.stream_observations.native = SimpleNamespace(pool=self.pool)
        self.tick()
        self.reader.lag_ms = 120
        self.tick()
        sample = self.capture.report('admin')['resources'][-1]
        self.assertEqual(sample['reader']['pool'], 'faceid_watcher')
        self.assertEqual(sample['reader']['lag_ms'], 120)
        self.assertIn('drift_ms_per_s', sample['reader'])

    def test_the_frigate_pool_is_still_named(self):
        self.tick()
        self.tick()
        self.assertEqual(self.capture.report('admin')['resources'][-1]['reader']['pool'], 'frigate')


if __name__ == '__main__':
    unittest.main()
