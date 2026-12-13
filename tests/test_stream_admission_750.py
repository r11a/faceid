"""Warm-reader admission and replay protection."""
import time
import unittest
from unittest.mock import Mock

import numpy as np
import test_stream_observation as scenarios


class WarmReaderTests(unittest.TestCase):
    def setUp(self):
        f = self.f = scenarios.StreamTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        self.calls = []

        def detect(reader, *, admit):
            record = dict(reader.frame_record(), processing_age_ms=0)
            if not admit(record):
                record['processing_rejected'] = 'duplicate_frame'
                return record, []
            self.calls.append(record['sequence'])
            return record, [f.face(record['sequence'])]

        f.engine.detect_frame_record = detect

    def warm_frame(self):
        self.f.reader.record = dict(sequence=1, generation=1, arrived=time.monotonic(),
                                    pts_ms=1250, image=np.ones((100, 100, 3), np.uint8))

    def test_pre_event_image_is_skipped_and_cannot_be_replayed(self):
        f = self.f
        self.warm_frame()
        session = f.trigger()
        f.m._step('front')
        f.reader.record.update(sequence=2, arrived=time.monotonic(), pts_ms=1500)
        f.m._step('front')
        self.assertEqual(self.calls, [])
        self.assertEqual(f.m.counters['duplicate_images_skipped'], 1)
        f.p.liveness.analyze.assert_not_called()
        for n in (3, 4, 5):
            f.frame(n)
        self.assertEqual(self.calls, [3, 4, 5])
        self.assertEqual(session['st']['stream_samples'], 3)
        self.assertEqual(f.integration._queue.qsize(), 1)

    def test_shared_frame_still_runs_for_older_event(self):
        f = self.f
        older = f.trigger('older')
        self.warm_frame()
        newer = f.trigger('newer')
        f.m._step('front')
        self.assertEqual(self.calls, [1])
        # Competing identical anchors remain ambiguous.
        for session in (older, newer):
            self.assertEqual(session['st']['stream_samples'], 0)
        self.assertTrue(f.integration._queue.empty())

    def test_fallback_reader_skips_detection_too(self):
        f = self.f
        del f.engine.detect_frame_record
        self.warm_frame()
        session = f.trigger()
        session['anchor'] = f.face(0).normed_embedding
        session['anchor_strong'] = True
        f.engine.detect_faces = Mock(return_value=[])
        f.m._step('front')
        f.engine.detect_faces.assert_not_called()
