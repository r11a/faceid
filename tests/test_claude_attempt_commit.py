"""6.8.7: the Access1 attempt row commits without a disk flush; the reservation is timed.

7.6.11: the row lives in its own journal (access1-requests.db), not in the history database."""
from contextlib import closing
import sqlite3
import tempfile
import unittest
from pathlib import Path

from app.audit import AuditStore
import tests.test_access1 as base


class AttemptCommitTests(unittest.TestCase):
    setUp = base.Access1Tests.setUp
    event = base.Access1Tests.event
    ready = base.Access1Tests.ready

    def test_attempt_row_commits_with_normal_sync_in_wal(self):
        self.ready()
        self.assertEqual(self.integration.present(self.event())['state'], 'accepted')
        journal = self.integration.journal
        self.assertEqual(journal._con.execute('PRAGMA synchronous').fetchone()[0], 1)   # NORMAL
        self.assertEqual(journal._con.execute('PRAGMA journal_mode').fetchone()[0], 'wal')
        with closing(sqlite3.connect(journal.path)) as con:     # committed, visible to others
            self.assertEqual(con.execute('SELECT COUNT(*) FROM access1_attempts').fetchone()[0], 1)

    def test_duplicate_is_still_refused_and_never_posted_twice(self):
        self.ready()
        self.integration.present(self.event())
        self.assertEqual(self.integration.present(self.event())['state'], 'duplicate')
        self.assertEqual([c.args[0] for c in self.integration.transport.call.call_args_list], ['POST'])

    def test_the_reservation_is_timed(self):
        self.ready()
        stages = []
        self.integration._timing = lambda event, stage, started: stages.append(stage)
        self.integration.present(self.event())
        order = ['access1_pre_insert', 'access1_attempt_insert', 'access1_pre_post']
        self.assertEqual([s for s in stages if s in order], order)

    def test_history_connections_use_normal_wal_sync(self):
        with tempfile.TemporaryDirectory() as temp:
            store = AuditStore(Path(temp) / 'audit.db')
            with store._connection() as con:
                self.assertEqual(con.execute('PRAGMA synchronous').fetchone()[0], 1)


if __name__ == '__main__':
    unittest.main()
