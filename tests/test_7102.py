"""7.10.2: the 7.9.11 entry checks beside our recovery; an unusable picture does not keep a CPU core busy."""
import os
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

from app import access1_receipts, native_source
from app.live_frames import LiveFrameReader

URL = "rtsp://10.0.0.1/1"


class WaitTests(unittest.TestCase):
    """Somebody is at the door, the video restarted and there is no accepted picture yet."""

    def setUp(self):
        engine = SimpleNamespace(native_device="GPU.0", backend_generation=0)
        source = SimpleNamespace(clock=time.monotonic, wall=time.time, processor=SimpleNamespace(engine=engine),
                                 identity=lambda event: None, recognized=lambda event: False)
        self.w = native_source.Watcher(source, "door", URL, {"liveness_mode": "required", "fast_recognition": True})
        self.w.shadow = False
        self.w.people = [SimpleNamespace(event="e", opened=time.monotonic(), streak=2, settled=False)]
        self.w.last_frame_at = time.monotonic()
        self.reader = self.w.reader = LiveFrameReader(URL)
        self.reader.gpu, self.reader.state = True, "streaming"

    def decode(self, sequence, age=0.0):
        with self.reader._decoded_changed:
            self.reader.decoded = {"sequence": sequence, "generation": 0, "arrived": time.monotonic() - age,
                                   "pts_ms": sequence, "image": np.zeros((9, 9, 3), np.uint8)}
            self.reader._decoded_changed.notify_all()

    def wait(self):
        began = time.monotonic()
        self.w._wait_next(began, time.monotonic)
        return time.monotonic() - began

    def test_an_unusable_picture_ends_one_wait_only(self):
        self.decode(7, age=5)
        self.assertLess(self.wait(), .05)
        self.assertGreater(self.wait(), .1)
        self.assertGreater(self.wait(), .1)

    def test_every_new_picture_is_used_at_once(self):
        for sequence in (1, 2, 3):
            self.decode(sequence)
            self.assertLess(self.wait(), .05)

    def test_a_picture_that_arrives_during_the_wait_ends_it(self):
        self.decode(1, age=5)
        self.wait()
        timer = threading.Timer(.03, self.decode, (2,))
        timer.start()
        self.addCleanup(timer.join)
        self.assertLess(self.wait(), .1)

    def test_a_restarted_stream_with_the_same_number_is_new(self):
        self.decode(1)
        self.wait()
        with self.reader._decoded_changed:
            self.reader.decoded = dict(self.reader.decoded, generation=1)
        self.assertLess(self.wait(), .05)


class ReceiptTests(unittest.TestCase):
    SITE = {"FACEID_HA_RECEIPTS": "door:alice", "FACEID_ADDON": "1", "SUPERVISOR_TOKEN": "x"}

    def test_receipts_are_off_until_asked_for_and_never_in_standalone(self):
        with patch.dict(os.environ, {**self.SITE, "FACEID_EDITION": ""}):
            self.assertIsNotNone(access1_receipts.configured())
        with patch.dict(os.environ, {**self.SITE, "FACEID_EDITION": "standalone"}):
            self.assertIsNone(access1_receipts.configured())
        with patch.dict(os.environ, {**self.SITE, "FACEID_EDITION": "", "FACEID_HA_RECEIPTS": ""}):
            self.assertIsNone(access1_receipts.configured())
