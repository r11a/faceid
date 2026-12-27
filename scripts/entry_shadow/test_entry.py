"""Checks for the entry scheduler. No video source, models or controller."""

import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
from app.native_source import Watcher, _Person
from entry import EntryWatcher


class Reader:
    generation = 1
    gpu_decoding = True

    def wait_for_change(self, key, timeout):
        pass


class EntryTests(unittest.TestCase):
    def setUp(self):
        self.now = 9.0
        self.img = np.full((72, 128, 3), 100, np.uint8)
        self.profile = {
            "event_source": "native",
            "liveness_mode": "required",
            "fast_recognition": True,
            "trigger_fps": 2,
        }
        self.state = {
            "direct_local": True,
            "local_sample_at": self.now,
            "liveness": {"mode": "required"},
            "liveness_history": [{"state": "insufficient", "live": None}],
        }
        self.engine = SimpleNamespace(native_device="GPU.0", backend_generation=0)
        self.source = SimpleNamespace(
            clock=lambda: self.now,
            processor=SimpleNamespace(
                engine=self.engine,
                events={"e": self.state},
                access1=SimpleNamespace(door_camera=lambda c: c == "entry"),
            ),
            recognized=lambda _: False,
            identity=lambda _: None,
        )
        self.w = w = EntryWatcher(self.source, "entry", "test", self.profile)
        w.entry_sample_wake = True
        w.reader = Reader()
        w.reader.wait_for_change = Mock(return_value=(1, 8))
        w.reader.frame_key = Mock(return_value=(1, 8))
        w.reader.motion_image = Mock(return_value=self.img)
        w.last_frame = (1, 7)
        w.last_frame_at = w.searched_at = self.now
        w.last_pts = 9000
        w.last_backend_generation = 0
        w._vote_shape = self.img.shape[:2]
        w._motion_wake = True
        w._idle_view = w._preview(np.zeros_like(self.img))
        w.state = "no_face"
        w.empty_since = self.now - 4

    def approach(self):
        w = self.w
        w._motion_wake = False
        w.state = "face"
        w.empty_since = None
        w._single_frame = True
        person = _Person((8, 8, 64, 68), self.now)
        person.event, person.streak = "e", 1
        w.people = [person]

    def wait(self):
        with patch.object(Watcher, "_wait_next") as native:
            self.w._wait_next(9.0, self.source.clock)
        return native

    def test_only_native_test_entrance_with_required_liveness(self):
        for profile in (
            dict(self.profile, liveness_mode="local_only"),
            dict(self.profile, liveness_mode="off"),
            dict(self.profile, event_source="native_shadow"),
        ):
            with self.assertRaises(ValueError):
                EntryWatcher(self.source, "entry", "test", profile)
        with self.assertRaises(ValueError):
            EntryWatcher(self.source, "other", "test", self.profile)

    def test_motion_wakes_once_without_new_priority(self):
        self.wait().assert_not_called()
        self.w.reader.wait_for_change.assert_called_once_with((1, 7), 0.125)
        self.assertFalse(self.w._motion_wake)
        self.assertIsNone(self.w.active)
        self.w.last_frame = (1, 8)
        self.wait().assert_called_once()
        self.w.reader.wait_for_change.assert_called_once()

    def quality(self, **changes):
        gate = {"candidate_count": 1, "usable_count": 0, "size_rejected_count": 1, "roi_rejected_count": 0,
                    "score_rejected_count": 0, "detection_rejected_count": 0, "minimum_face_px": 84, "largest_face_px": 81}
        gate.update(changes)
        self.w._offer_quality_turn(gate)

    def preparing(self):
        self.approach()
        self.w.entry_quality = True
        self.state.pop("local_sample_at")
        self.state.pop("liveness_history")

    def test_detail_request_expires_and_requires_a_single_bound_near_miss(self):
        self.preparing()
        self.source.processor.min_face_quality = .35
        w = self.w
        self.assertFalse(hasattr(w._selection(True)["around"], "minimum"))
        self.quality()
        self.assertEqual(w._selection(True)["around"].minimum, 84)
        self.assertFalse(hasattr(w._selection(False)["around"], "minimum"))
        with (
            patch.object(w.people[0], "event", "replacement"),
            patch.dict(self.source.processor.events, {"replacement": dict(self.state)}),
        ):
            self.assertFalse(hasattr(w._selection(True)["around"], "minimum"))
        with patch.object(w, "people", w.people * 2):
            self.assertFalse(hasattr(w._selection(True)["around"], "minimum"))
        with patch.object(w, "missing_frame", True):
            self.assertFalse(hasattr(w._selection(True)["around"], "minimum"))
        for key in ("done", "liveness_blocked", "access_submitted", "local_only"):
            with patch.dict(self.state, {key: True}):
                self.assertFalse(hasattr(w._selection(True)["around"], "minimum"))
        w._single_frame = False
        self.assertFalse(hasattr(w._selection(True)["around"], "minimum"))
        w._single_frame = True
        self.engine.backend_generation = 9
        self.assertFalse(hasattr(w._selection(True)["around"], "minimum"))
        self.engine.backend_generation = 0
        w.reader.generation = 2
        self.assertFalse(hasattr(w._selection(True)["around"], "minimum"))
        w.reader.generation = 1
        w.people[0].opened -= 1.6
        self.assertFalse(hasattr(w._selection(True)["around"], "minimum"))

    def test_detail_continues_for_pending_live_proof_without_clearing_the_access_block(self):
        self.preparing()
        self.source.processor.min_face_quality = .35
        self.quality()
        w = self.w
        self.state.update(
            liveness_blocked=True, local_sample_at=w.last_frame_at,
            liveness_history=[{"state": "live", "live": True}], liveness_subject="p",
            liveness={"mode": "required", "state": "pending"}, stream_samples=1,
            stream_liveness={"state": "pending", "live_frames": 1, "required_frames": 3},
        )
        self.assertEqual(w._selection(True)["around"].minimum, 84)
        self.assertTrue(self.state["liveness_blocked"])
        self.assertEqual(w.quality_turns, 1)
        for key, value in (
            ("liveness_subject", None), ("stream_samples", 0), ("local_sample_at", self.now - .1),
            ("stream_liveness", {"state": "spoof"}), ("liveness_history", [{"live": False}]),
            ("access_submitted", True), ("done", True)
        ):
            with patch.dict(self.state, {key: value}):
                self.assertFalse(hasattr(w._selection(True)["around"], "minimum"), key)

    def test_detail_requires_a_unique_matching_crop_and_an_actual_size_miss(self):
        from independent import IndependentEngine

        self.preparing()
        self.source.processor.min_face_quality = .35
        self.quality()
        regions = self.w._selection(True)["around"]
        image = np.random.default_rng(3).integers(0, 255, (480, 640, 3), dtype=np.uint8)
        base = SimpleNamespace(bbox=(10, 10, 84, 96), det_score=.85, kps=None)
        detail = SimpleNamespace(bbox=(7, 9, 93, 100), det_score=.87, kps=None)
        other = SimpleNamespace(bbox=(115, 10, 215, 132), det_score=.95, kps=None)
        engine = object.__new__(IndependentEngine)
        engine._detect_faces = Mock(return_value=[base])
        engine._detect_around = Mock(return_value=([detail], False))
        self.assertEqual(engine._search(image, regions, True), ([detail], True))
        engine._detect_around.assert_called_once()
        weak = SimpleNamespace(bbox=detail.bbox, det_score=.4, kps=None)
        for proposal in (
            ([detail, other], False), ([detail], True), ([other], False), ([], False),
            ([base], False), ([weak], False),
        ):
            engine._detect_around.return_value = proposal
            self.assertEqual(engine._search(image, regions, True), ([base], True))
        engine._detect_around.reset_mock()
        self.assertEqual(engine._search(image, list(regions), True), ([base], True))
        distant = SimpleNamespace(bbox=(8, 8, 73, 82), det_score=.85, kps=None)
        for faces in ([detail], [base, other], [distant], [SimpleNamespace(bbox=base.bbox, det_score=.4, kps=None)]):
            engine._detect_faces.return_value = faces
            self.assertEqual(engine._search(image, regions, True), (faces, True))
        engine._detect_around.assert_not_called()

    def test_late_approach_wakes_once_without_proof_or_priority(self):
        self.preparing()
        self.quality()
        self.w.people[0].opened = self.now - 1.7
        before = dict(self.state)
        self.assertFalse(self.w._pad_followup(approaching=True))
        self.assertFalse(self.w._pad_followup())
        self.wait().assert_not_called()
        self.wait().assert_called_once()
        self.assertEqual(before, self.state)
        self.assertFalse(self.w.people[0].priority_used)
        self.w.reader.wait_for_change.assert_called_once_with((1, 7), 0.125)

    def test_late_approach_can_begin_with_fresh_native_probe_or_pending_proof(self):
        for proof in (False, True):
            self.setUp()
            self.preparing()
            self.w.people[0].opened = self.now - 1.8
            if proof:
                self.state.update(liveness_history=[{"state": "live", "live": True}],
                                  stream_liveness={"state": "pending"}, liveness_subject="p",
                                  stream_samples=1, local_sample_at=self.now)
            else:
                self.state.update(night_probe_at=self.now)
            self.wait().assert_not_called()

    def test_late_wake_requires_single_fresh_approach_on_same_stream(self):
        for change in ("expired", "different", "multi", "missing", "spoof", "done", "local_only",
                       "access_submitted", "cpu", "stale", "engine", "reopened", "distant", "disabled"):
            with self.subTest(change=change):
                self.setUp()
                self.preparing()
                w = self.w
                if change != "distant":
                    self.quality()
                w.people[0].opened = self.now - (3.2 if change == "expired" else 1.7)
                if change == "different":
                    self.source.processor.events["other"] = self.state
                    w.people[0].event = "other"
                elif change == "multi":
                    w._single_frame = False
                elif change == "missing":
                    w.missing_frame = True
                elif change == "spoof":
                    self.state.update(liveness_history=[{"state": "spoof", "live": False}])
                elif change == "cpu":
                    self.engine.native_device = "CPU"
                elif change == "stale":
                    w.last_frame_at -= 2
                elif change == "engine":
                    w.last_backend_generation = self.engine.backend_generation = 1
                elif change == "reopened":
                    w.reader.generation = 2
                    w.last_frame = (2, 7)
                elif change == "disabled":
                    w.entry_quality = False
                else:
                    self.state[change] = True
                self.wait().assert_called_once()
                w.reader.wait_for_change.assert_not_called()

    def test_quality_hint_uses_existing_approach_lane_without_evidence(self):
        self.preparing()
        before = dict(self.state)
        self.quality()
        self.assertEqual(self.w._pad_followup(approaching=True), self.w.people)
        self.assertFalse(self.w._pad_followup())
        self.wait().assert_not_called()
        self.assertEqual(before, self.state)
        self.assertFalse(self.w.people[0].priority_used)
        self.assertEqual(self.w.quality_turns, 1)

    def test_no_quality_burst_on_other_rejections_or_distant_face(self):
        self.preparing()
        for key, value in (("usable_count", 1), ("candidate_count", 2), ("score_rejected_count", 1),
                           ("roi_rejected_count", 1), ("detection_rejected_count", 1),
                           ("size_rejected_count", 0), ("largest_face_px", 50)):
            with self.subTest(key=key):
                self.quality(**{key:value})
                self.assertFalse(self.w._pad_followup(approaching=True))
        self.assertEqual(self.w.quality_turns, 0)

    def test_quality_budget_stops_on_any_evidence_change_or_stale_frame(self):
        self.preparing()
        self.quality()
        w = self.w
        for obj, key, value in ((w, "entry_quality", False), (w, "people", w.people * 2),
                                (w, "_single_frame", False), (w, "missing_frame", True),
                                (w, "last_frame", (1, 9)), (w.reader, "generation", 2),
                                (self.engine, "backend_generation", 2), (w.people[0], "event", "other"),
                                (w, "last_frame_at", 1), (w, "fast_recognition", False)):
            with self.subTest(key=key), patch.object(obj, key, value):
                self.assertFalse(w._pad_followup(approaching=True))
        for changes in ({"done": True}, {"stream_samples": 1}, {"access_submitted": True},
                        {"liveness_history": [{"live": False}]}, {"local_only": True}):
            with patch.dict(self.state, changes):
                self.assertFalse(w._pad_followup(approaching=True))
        w.stop_event.set()
        self.assertFalse(w._pad_followup(approaching=True))

    def test_only_six_quality_turns_per_event_and_never_twice_for_one_decode(self):
        self.preparing()
        w = self.w
        for i in range(7):
            w.last_frame = (1, 7 + i)
            self.quality()
            self.assertEqual(bool(w._pad_followup(approaching=True)), i < 6)
            self.quality()
        self.assertEqual(w.quality_turns, 6)

    def test_invalid_motion_rejoins_normal_schedule(self):
        for current, notified, image in (
            ((1, 8), (1, 8), None),
            ((1, 8), (1, 8), np.zeros_like(self.img)),
            ((1, 7), (1, 7), self.img),
            ((2, 8), (2, 8), self.img),
            (None, (1, 8), self.img),
            ((1, 8), None, self.img),
        ):
            self.w._entry_waited = None
            self.w._motion_wake = True
            self.w.reader.frame_key.return_value = current
            self.w.reader.wait_for_change.return_value = notified
            self.w.reader.motion_image.return_value = image
            self.wait().assert_called_once()
            self.assertFalse(self.w._motion_wake)

    def test_moving_approach_does_not_fall_back_to_half_second_gap(self):
        w = self.w
        w.entry_lead = True
        short = []
        for n in range(7, 14):
            w.last_frame = (1, n)
            w.last_frame_at = self.now
            w.reader.frame_key.return_value = w.reader.wait_for_change.return_value = (1, n + 1)
            with patch.object(Watcher, "_wait_next") as native:
                w._wait_next(self.now, self.source.clock)
                short.append(not native.called)
            self.assertFalse(w._motion_wake)
            self.assertIsNone(w.active)
            self.assertEqual(w.people, [])
            self.now += .1
        self.assertEqual(short, [True] * 5 + [False, False])

    def test_lead_turns_expire_on_lost_motion_reconnect_or_face(self):
        for transition in ("still", "restart", "face", "timeout", "missing", "stopped", "device"):
            with self.subTest(transition=transition):
                self.setUp()
                w = self.w
                w.entry_lead = True
                self.wait().assert_not_called()
                w.last_frame = (1, 8)
                w.reader.frame_key.return_value = w.reader.wait_for_change.return_value = (1, 9)
                if transition == "still":
                    w.reader.motion_image.return_value = np.zeros_like(self.img)
                if transition == "restart":
                    w.reader.generation = 2
                    w.last_frame = (2, 1)
                    w.reader.frame_key.return_value = w.reader.wait_for_change.return_value = (2, 2)
                if transition == "face":
                    w.state = "face"
                if transition == "timeout":
                    self.now += .8
                    w.last_frame_at = self.now
                if transition == "missing":
                    w.missing_frame = True
                if transition == "stopped":
                    w.stop_event.set()
                if transition == "device":
                    self.engine.backend_generation = w.last_backend_generation = 2
                self.wait().assert_called_once()

    def test_initial_empty_reader_waits_for_first_new_decode_only(self):
        self.w.entry_lead = True
        self._check_initial_wake()

    def test_preview_starts_on_fresh_decode_without_continuous_lead(self):
        self.w.entry_lead = False
        self.w.entry_start_wake = True
        self._check_initial_wake()

    def _check_initial_wake(self):
        w = self.w
        w.last_frame = w.last_frame_at = None
        w._motion_wake = False
        w.missing_frame = True
        self.wait().assert_not_called()
        self.assertIsNone(w.last_frame)
        self.assertIsNone(w.active)
        self.assertEqual(w._woken_by, (1, 8))
        w.reader.wait_for_change.return_value = (1, 9)
        self.wait().assert_not_called()
        self.assertEqual(w.reader.wait_for_change.call_args.args[0], (1, 8))

    def test_approach_gets_one_wake_not_a_vote(self):
        self.approach()
        w = self.w
        self.now += 0.05
        w._full_due = 9.08
        self.wait().assert_not_called()
        self.assertAlmostEqual(w.reader.wait_for_change.call_args.args[1], 0.03)
        self.wait().assert_called_once()
        w.reader.wait_for_change.assert_called_once()
        self.assertEqual(w.last_frame, (1, 7))
        self.assertFalse(w.people[0].priority_used)
        self.assertNotIn("stream_samples", self.state)
        self.assertTrue(w._pad_followup(approaching=True))
        w._approach_turn_event = "e"
        w.last_frame = (1, 8)
        self.wait().assert_called_once()
        w.reader.wait_for_change.assert_called_once()

    def test_no_early_wake_on_untrusted_evidence(self):
        self.approach()
        w = self.w
        for obj, key, value in (
            (w, "entry_sample_wake", False),
            (w, "fast_recognition", False),
            (w, "_single_frame", False),
            (w, "missing_frame", True),
            (w, "last_frame_at", 1.0),
            (w, "_full_due", 8.9),
            (w.reader, "generation", 2),
            (self.engine, "native_device", "CPU"),
            (self.engine, "backend_generation", 1),
        ):
            w._entry_waited = None
            with self.subTest(key=key), patch.object(obj, key, value):
                self.wait().assert_called_once()
                w.reader.wait_for_change.assert_not_called()
        for changes in (
            {"liveness_history": [{"state": "spoof", "live": False}]},
            {"local_sample_at": 7},
            {"stream_samples": 1},
            {"done": True},
        ):
            w._entry_waited = None
            with patch.dict(self.state, changes):
                self.wait().assert_called_once()
                w.reader.wait_for_change.assert_not_called()

    def test_burst_uses_full_detector_with_native_fallback(self):
        self.approach()
        w = self.w
        self.now += 0.1
        record = {"image": self.img, "generation": 1, "sequence": 8, "arrived": self.now, "pts_ms": 9100}
        boxes = [w.people[0].bbox]
        self.assertEqual(Watcher._entry_region(w, record), (boxes, False))
        self.assertEqual(w._entry_region(record), (boxes, True))
        self.assertEqual(w._entry_region(dict(record, generation=2)), ((), True))
        w.entry_sample_wake = False
        self.assertEqual(w._entry_region(record), (boxes, False))
