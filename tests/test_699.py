"""6.9.9: keep-open cameras, 6.9.5 lag check toggle, bounded audit queue, native test and shape check."""
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

from app import live_frames, resources
from app import setup_wizard as setup
from app.camera_profiles import CameraProfiles
from app.keep_open import KeepOpen
from app.live_frames import LiveFramePool, LiveFrameReader
from app.mqtt_listener import EventProcessor
from tests.test_claude_drift_and_order import feed
from tests.test_resources_698 import FakeEngine, FakeReader


class StubReader:
    def __init__(self, url, decode=None):
        self.url, self.decode, self.stopped, self.thread = url, decode, False, None
        self.encode_jpeg = True

    def start(self):
        pass

    def stop(self):
        self.stopped = True


class KeepOpenProfileTests(unittest.TestCase):
    def test_switch_is_stored_kept_by_a_studio_save_and_removed_when_off(self):
        with tempfile.TemporaryDirectory() as tmp:
            profiles = CameraProfiles(Path(tmp) / "camera_profiles.json")
            profiles.set_enabled("door", True)
            self.assertTrue(profiles.set_keep_open("door", True)["keep_open"])
            profiles.update("door", min_face_px=60, role="entry")
            self.assertTrue(profiles.get("door")["keep_open"])
            self.assertEqual(profiles.keep_open_cameras(), ["door"])
            profiles.set_keep_open("door", False)
            self.assertNotIn("keep_open", json.loads(profiles.path.read_text())["door"])
            self.assertFalse(profiles.get("door")["keep_open"])
            self.assertRaises(ValueError, profiles.set_keep_open, "door", "yes")


class KeptPoolTests(unittest.TestCase):
    def setUp(self):
        patcher = patch.object(live_frames, "LiveFrameReader", StubReader)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.pool = LiveFramePool()

    def test_kept_reader_survives_the_end_of_an_event_and_is_released_when_dropped(self):
        pool = self.pool
        pool.set_kept({"door": "rtsp://f/door"})
        reader = pool.readers["door"]
        self.assertFalse(reader.encode_jpeg)
        self.assertIs(pool.acquire_observation("door", "rtsp://f/door"), reader)
        pool.release_observation("door")
        self.assertIs(pool.readers.get("door"), reader)
        self.assertNotIn("door", pool.lingering)
        pool.set_kept({})
        self.assertNotIn("door", pool.readers)
        self.assertTrue(reader.stopped)

    def test_a_new_decode_applies_only_when_no_event_uses_the_reader(self):
        pool = self.pool
        pool.set_kept({"door": "rtsp://f/door"})
        first = pool.readers["door"]
        pool.acquire_observation("door", "rtsp://f/door")
        with patch.dict(live_frames.CAMERA_DECODE, {"door": (True, 1920, 3)}):
            pool.set_kept({"door": "rtsp://f/door"})
            self.assertIs(pool.readers["door"], first)       # event running: untouched
            pool.release_observation("door")
            pool.set_kept({"door": "rtsp://f/door"})
            self.assertIsNot(pool.readers["door"], first)
            self.assertEqual(pool.readers["door"].decode, (True, 1920, 3))

    def test_keeper_keeps_only_enabled_trusted_stream_cameras(self):
        with tempfile.TemporaryDirectory() as tmp:
            profiles = CameraProfiles(Path(tmp) / "camera_profiles.json")
            for camera in ("door", "untrusted", "off"):
                profiles.update(camera, min_face_px=48, role="entry", observation_source="frigate_restream",
                                trust_local_video_network=camera != "untrusted")
            for camera in ("door", "snap", "untrusted", "off"):
                profiles.set_keep_open(camera, True)
            frigate = SimpleNamespace(_live_url=lambda camera: f"rtsp://f/{camera}", live_frames=self.pool)
            processor = SimpleNamespace(camera_profiles=profiles, frigate=frigate,
                                        camera_enabled=lambda camera: camera != "off")
            keeper = KeepOpen(processor)
            self.assertEqual(keeper.sources(), {"door": "rtsp://f/door"})
            keeper.sync()
            self.assertEqual(set(self.pool.kept_sources), {"door"})


class LagToggleTests(unittest.TestCase):
    def tearDown(self):
        live_frames.STRICT_LAG = True

    def test_follow_mode_matches_694(self):
        live_frames.STRICT_LAG = False
        reader = LiveFrameReader("rtsp://fixture/front")
        feed(reader, 180)
        self.assertEqual(reader.rejections.get("buffering_growth", 0), 0)
        self.assertGreater(reader.drift_ms, 2000)

    def test_follow_and_strict_reject_decoder_lag_above_drift_limit(self):
        for strict in (False, True):
            reader = LiveFrameReader("rtsp://fixture/front")
            reader.strict_lag = strict
            for n in range(1, 751):
                reader.note_read(.126)
                accepted = reader.accept_position(n * 120, 100 + n * .126, 100)
            self.assertFalse(accepted)
            if strict:
                self.assertGreater(reader.lag_ms, 4400)
            else:
                self.assertGreater(reader.lag_ms, 2000)
                self.assertLessEqual(reader.drift_rate, 25)

    def test_strict_check_is_the_695_rule(self):
        reader = LiveFrameReader("rtsp://fixture/front")
        reader.strict_lag = True
        for n in range(1, 501):   # the 6.9.5 test: a slow decoder cannot pass as clock drift
            reader.note_read(.126)
            accepted = reader.accept_position(n * 120, 100 + n * .126, 100)
        self.assertFalse(accepted)
        self.assertGreater(reader.rejections["buffering_growth"], 0)
        self.assertEqual(reader.drift_ms, 0)

    def test_effective_configuration_reports_selected_check(self):
        processor = SimpleNamespace(camera_profiles=None, cameras=set())
        live_frames.STRICT_LAG = False
        self.assertEqual(setup.effective_config({}, processor)["reader"]["lag_check"], "follow")
        live_frames.STRICT_LAG = True
        self.assertEqual(setup.effective_config({}, processor)["reader"]["lag_check"], "strict")


class AuditQueueTests(unittest.TestCase):
    """6.9.5 port (the 6.9.5 tests, plus a flush after shutdown)."""

    def test_slow_pending_write_cannot_overwrite_final_evidence(self):
        processor = EventProcessor.__new__(EventProcessor)
        processor.audit_async = True
        gate, finished = threading.Event(), threading.Event()
        writes = []
        processor._audit_later(lambda: (gate.wait(5), writes.append("pending")))

        def finalize():
            processor._audit_flush(timeout=.01)
            writes.append("final")
            finished.set()
        thread = threading.Thread(target=finalize)
        thread.start()
        try:
            self.assertFalse(finished.wait(.1))
        finally:
            gate.set()
            thread.join(5)
            processor._audit_executor.shutdown(wait=True)
        self.assertEqual(writes, ["pending", "final"])

    def test_full_audit_queue_never_blocks_and_keeps_final_writes_in_order(self):
        # 7.6.11: the blocking queue was what froze recognition for 13 s on 17 Dec 2026.
        processor = EventProcessor.__new__(EventProcessor)
        processor.audit_async = True
        gate, submitted = threading.Event(), threading.Event()
        writes = []
        with patch("app.mqtt_listener.AUDIT_QUEUE_LIMIT", 2):
            processor._audit_later(lambda: (gate.wait(5), writes.append(1)))
            time.sleep(.05)
            processor._audit_later(writes.append, 2)
            processor._audit_later(writes.append, 3)

            def submit():
                processor._audit_later(writes.append, 4)            # dropped: the queue is full
                processor._audit_later(writes.append, 5, _final=True)
                submitted.set()
            thread = threading.Thread(target=submit)
            thread.start()
            try:
                self.assertTrue(submitted.wait(1))
            finally:
                gate.set()
                thread.join(5)
                processor._audit_flush()
                processor._audit_executor.shutdown(wait=True)
        self.assertEqual(writes, [1, 2, 3, 5])
        self.assertEqual(processor.history_status()['writer']['dropped'], 1)

    def test_flush_after_shutdown_returns(self):
        processor = EventProcessor.__new__(EventProcessor)
        processor.audit_async = True
        processor._audit_later(lambda: None)
        processor._audit_executor.shutdown(wait=True)
        processor._audit_flush(timeout=.01)


class NativeTest699(unittest.TestCase):
    def test_records_live_detections_while_paused_and_reports_the_rate(self):
        with tempfile.TemporaryDirectory() as tmp:
            reader = FakeReader()
            pool = SimpleNamespace(observation_sources={"door": "rtsp://f/door"},
                                   acquire_calibration=lambda camera, url: reader)
            frigate = SimpleNamespace(live_url=lambda camera: "rtsp://f/door", live_frames=pool)
            test = resources.NativeDetectorTest(SimpleNamespace(frigate=frigate), FakeEngine(), Path(tmp))
            test.note_live_faces("door", [], {})            # not running: ignored
            test.start("door", 4, 5)
            deadline = time.monotonic() + 3
            while getattr(test, "_handle", None) is None and time.monotonic() < deadline:
                time.sleep(0.02)
            face = SimpleNamespace(det_score=0.8, bbox=(0, 0, 70, 80))
            record = {"arrived": time.monotonic() - 0.2, "image": np.zeros((720, 1280, 3), np.uint8)}
            test.note_live_faces("door", [face], record)
            test.note_live_faces("yard", [face], record)    # another camera: ignored
            test.note_live_faces("door", [], record)
            summary = test.stop()["summary"]
            self.assertEqual((summary["live_frames"], summary["face_frames"], summary["frames"]), (2, 1, 0))
            self.assertTrue(summary["keeps_video_open"])
            self.assertEqual(summary["requested_fps"], 4)
            lines = [json.loads(line) for line in test.log_file().read_text().splitlines()]
            face_line = next(line for line in lines if line["type"] == "face")
            self.assertEqual((face_line["source"], face_line["frame"]), ("live", [1280, 720]))
            self.assertGreaterEqual(face_line["lag_ms"], 200)
            self.assertLess(face_line["seen"], face_line["t"])


class ShapeCheckTests(unittest.TestCase):
    def test_same_rule_as_the_box_mapping(self):
        self.assertTrue(setup.box_mapping_ok(2560, 1440, 1280, 720))
        self.assertTrue(setup.box_mapping_ok(640, 360, 1280, 720))
        self.assertFalse(setup.box_mapping_ok(704, 576, 1280, 720))   # 4:3-like substream, 16:9 detect
        self.assertIsNone(setup.box_mapping_ok(640, 360, None, None))


if __name__ == "__main__":
    unittest.main()
