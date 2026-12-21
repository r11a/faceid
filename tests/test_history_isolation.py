"""Retention cannot block the ordered history writer or change privacy settings."""
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

from app.audit import AuditStore
from app.face_search import FaceSearch
from app.mqtt_listener import EventProcessor, RECORDS_HARD_LIMIT


class HistoryIsolation(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.audit = AuditStore(Path(folder.name) / "audit.db")
        self.search = FaceSearch(self.audit, None, None)
        self.p = EventProcessor.__new__(EventProcessor)
        self.p.audit, self.p.audit_async = self.audit, True
        self.audit.defer = lambda fn, *args, key=None, **kw: self.p._audit_later(
            fn, *args, _key=key, _final=key is None, **kw)
        self.addCleanup(self.drain)
        self.vector = np.ones(512, np.float32)
        self.crop = np.zeros((32, 32, 3), np.uint8)
        self.audit.start_event("a", "Face", time.time())

    def drain(self):
        for name in ("_audit_executor", "_retention_executor"):
            worker = getattr(self.p, name, None)
            if worker:
                worker.shutdown()

    def test_stalled_retention_does_not_delay_a_new_recognition(self):
        entered, resume, saved = threading.Event(), threading.Event(), threading.Event()
        prune = self.audit.prune_face_evidence

        def slow():
            entered.set()
            resume.wait(4)
            return prune()

        later = self.p._audit_later
        with patch.object(self.audit, "prune_face_evidence", slow):
            try:
                later(self.search.record, "a", self.vector, self.crop, _final=True)
                self.assertTrue(entered.wait(2))
                later(self.audit.start_event, "b", "Axis", time.time(), _final=True)
                later(self.audit.observation, "b", 1, "recognized", _final=True)
                later(self.audit.finalize, "b", "recognized", person="Bob", _final=True)
                later(saved.set, _final=True)
                self.assertTrue(saved.wait(1), "an indexed crop blocked the ordered writer")
                detail = self.audit.event_detail("b")
                self.assertEqual(detail["event"]["person"], "Bob")
                self.assertEqual(len(detail["observations"]), 1)
            finally:
                resume.set()

    def test_only_retained_files_are_inspected_and_capped_across_batches(self):
        with self.audit._connection() as con:
            con.executemany("INSERT INTO face_samples VALUES(?,?,?,?)",
                            [(str(i), "a", b"", i) for i in range(1400)])
        for i in range(401):
            (self.search.image_dir / f"{i}.jpg").write_bytes(b"x")
        (self.search.image_dir / "orphan.jpg").write_bytes(b"x")
        real, inspected = Path.is_file, []

        def probe(path):
            if path.parent == self.search.image_dir:
                inspected.append(path)
            return real(path)

        self.audit.evidence_unknown_max = 2
        with patch.object(Path, "is_file", probe):
            self.assertEqual(self.audit.prune_face_evidence(), 400)
        self.assertLessEqual(len(inspected), 402)
        self.assertEqual({p.stem for p in self.search.image_dir.glob("*.jpg")}, {"400", "399"})

    def test_queued_sweep_cannot_restore_old_retention_policy(self):
        queued = []
        self.audit.defer = lambda fn, *args, key=None, **kw: queued.append(lambda: fn(*args, **kw))
        self.audit._evidence_since_prune = 24
        self.audit.save_evidence("a", self.crop)
        self.assertTrue(queued)
        self.audit.prune_evidence(2, 1, 0, 0)
        for sweep in queued:
            sweep()
        self.assertEqual((self.audit.evidence_known_days, self.audit.evidence_unknown_days,
                          self.audit.evidence_known_max, self.audit.evidence_unknown_max), (2, 1, 0, 0))
        self.assertTrue(self.search.record("a", self.vector, self.crop))
        self.assertFalse(list(self.search.image_dir.glob("*.jpg")))

    def test_finalizer_defers_when_overflow_save_needs_the_event_lock(self):
        p = self.p
        p._jobs_lock, p._queued_jobs = threading.RLock(), set()
        p._flush_deferred_jobs = lambda: None
        p._records_pending = RECORDS_HARD_LIMIT
        p.retry_secs, p.clip_analysis = 0, False
        p._post_event = lambda *args, **kw: None
        st = dict(ended=True, created=time.time(), last_try=0, processing_lock=threading.Lock(),
                  direct_local=True, best_person="Bob")
        p.events = {"a": st}
        order = []
        with patch.object(p, "_audit_later", lambda fn, **kw: order.append(fn)), \
                patch.object(p, "_audit_flush", lambda: self.fail("flush would deadlock the writer")):
            p._save_off_thread(st, lambda: self.audit.finalize("a", "recognized", person="Bob"))
            p._finalize_events()
        self.assertIn("a", p.events)
        order[0]()
        p._finalize_events()
        self.assertNotIn("a", p.events)
        self.assertEqual(self.audit.event_detail("a")["event"]["person"], "Bob")

    def test_sampler_never_submits_overflow_while_finalizer_owns_the_lock(self):
        p = self.p
        p._records_pending = RECORDS_HARD_LIMIT
        saved = threading.Event()
        st = dict(ended=True, processing_lock=threading.Lock(), held_records=saved.set)
        with st["processing_lock"]:
            p._schedule_held_records("a", st)
            self.assertFalse(st.get("records_queued"))
        p._schedule_held_records("a", st)
        self.assertTrue(saved.wait(2))
        p._audit_flush()
        self.assertFalse(st.get("pending_overflow"))
