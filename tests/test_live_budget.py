"""7.8.0 live scheduling measurements must never change identity evidence."""
from types import SimpleNamespace
from unittest.mock import Mock, patch
import unittest

import numpy as np

from app.camera_profiles import MAX_NATIVE_CAMERAS
from app.clip_analyzer import ClipAnalyzer
from app.mqtt_listener import EventProcessor, STREAM_SOURCE
from app.recognition_capture import _scheduler_snapshot


class LiveBudgetTests(unittest.TestCase):
    def setUp(self):
        self.p = EventProcessor({"faceid": {}}, None, None, None)

    def sample(self, camera, wait=60):
        self.p.record_native_frame(camera, detect_wait_ms=wait, detect_ms=90, embed_wait_ms=5,
                                   embed_ms=50, age_ms=230, faces=1, detect_blocker="background")

    def test_metrics_are_bounded_by_camera_and_frame(self):
        for n in range(MAX_NATIVE_CAMERAS + 1):
            self.sample(str(n))
        for _ in range(140):
            self.sample("new", 0)
            self.p.record_native_quality("new", "distant")
        self.sample("new", 66)
        self.sample("new", float('nan'))
        frames = self.p.performance()["native_frames"]
        self.assertNotIn("0", frames)
        self.assertEqual(len(frames), MAX_NATIVE_CAMERAS)
        self.assertEqual(frames["new"]["grades"], {"distant": 128})
        self.assertEqual(frames["new"]["wait"], dict(samples=128, p50_ms=5, p95_ms=5))
        self.assertEqual(frames["new"]["over_50_ms"], 1)
        self.assertEqual(frames["new"]["detection_blockers"], {"background": 1})

    def test_clip_budget_expires_and_never_sleeps_on_live_path(self):
        with patch("app.mqtt_listener.time.monotonic", return_value=3) as now, \
                patch("app.mqtt_listener.time.sleep") as sleep:
            self.sample("a", 45)
            self.p._pace_archive()
            self.sample("a")
            sleep.assert_not_called()
            self.p._pace_archive()
            sleep.assert_called_once_with(.04)
            now.return_value = 5
            self.p._pace_archive()
            self.assertEqual(sleep.call_count, 1)
            self.assertEqual(self.p.performance()["archive_pacing"], {"active":False,"yields":1})

    def test_first_quality_clock_survives_without_supplying_a_vote(self):
        st = dict(native_event=True, direct_local=True, camera="c", mqtt_received_monotonic=10.,
                  confirmed_monotonic=12., detection_lead=.5, first_seen_quality_offset=.25,
                  first_usable_offset=.1)
        saved = st.copy()
        self.p._record_recognition_timing("event", st, STREAM_SOURCE, True)
        report = self.p.performance()
        self.assertEqual(st, saved)
        self.assertEqual(report["native_first_quality_to_recognition"]["c"]["p50_ms"], 1750)
        self.assertEqual(report["native_usable_to_recognition"]["c"]["p50_ms"], 1900)
        self.assertEqual(report["native_quality_to_recognition"], {})
        self.assertEqual(report["native_detection_to_candidate"], {})
        self.p._record_recognition_timing("event2", dict(st, first_candidate_at=11.), STREAM_SOURCE, True)
        self.assertEqual(self.p.performance()["native_detection_to_candidate"]["c"]["p50_ms"], 1500)

    def test_capture_keeps_confirmation_blockers_and_only_allowed_metrics(self):
        d = _scheduler_snapshot({"overlap":{"enabled":True,"pairs":9,"sensitive":"omitted"},
            "cameras":{"Axis":{"confirmation":{"calls":3,"blocked_by_ms":{"embed@Face":34}}}}})
        self.assertEqual(d["cameras"]["Axis"]["confirmation"]["blocked_by_ms"], {"embed@Face":34})
        self.assertEqual(d["overlap"], {"enabled":True,"pairs":9})

    def test_last_continuous_evidence_keeps_the_full_approach_clock(self):
        st = dict(native_event=True, direct_local=True, camera="Axis", mqtt_received_monotonic=10.,
                  confirmed_monotonic=22., detection_lead=1., first_usable_offset=.1,
                  continuous_usable_offset=11.25)
        self.p._record_recognition_timing("first", st, STREAM_SOURCE, True)
        report = self.p.performance()
        self.assertEqual(report["native_detection_to_recognition"]["Axis"]["p50_ms"], 13000)
        self.assertEqual(report["native_usable_to_recognition"]["Axis"]["p50_ms"], 11900)
        self.assertEqual(report["native_continuous_to_recognition"]["Axis"]["p50_ms"], 750)
        self.p._record_recognition_timing("future", dict(st, continuous_usable_offset=14.), STREAM_SOURCE, True)
        self.p._record_recognition_timing("other", dict(st, direct_local=False), STREAM_SOURCE, True)
        self.assertEqual(self.p.performance()["native_continuous_to_recognition"]["Axis"]["samples"], 1)

    @staticmethod
    def fake_inputs():
        img = np.full((100, 100, 3), 140, np.uint8)
        faces = [SimpleNamespace(bbox=np.array(box), det_score=.97) for box in
                 ([0,0,8,8], [10,10,70,70], [72,10,99,70])]
        engine = SimpleNamespace(detect_faces=Mock(return_value=faces), embed_face=Mock(),
                                 faces=Mock(), supports_embedding_timing=True)
        return engine, img, faces

    def test_clips_retain_subject_only_competitors_and_defer_others(self):
        engine, img, faces = self.fake_inputs()
        clip = ClipAnalyzer(engine, None, min_face_px=24, min_quality=0, max_faces_per_frame=1)
        clip._ranked_faces(img, [0,0,.7,1], None, False, 24)
        engine.embed_face.assert_called_once_with(img, faces[1])
        engine.faces.return_value = []
        clip._ranked_faces(img, None, None, True, 24)
        engine.faces.assert_called_once_with(img)

    def test_snapshot_embeds_only_the_selected_face(self):
        engine, img, faces = self.fake_inputs()
        self.p.engine = engine
        self.p.min_face_quality = 0
        self.p.min_face_px = 24
        self.p.frigate = SimpleNamespace(snapshot=Mock(return_value=img))
        self.p.events["s"] = self.p._new_event_state("s", "c", start_time=1.)
        self.p._process_face = Mock()
        self.p._process("s")
        engine.embed_face.assert_called_once_with(img, faces[1])
        self.assertIs(self.p._process_face.call_args.args[3], faces[1])
        engine.faces.assert_not_called()
