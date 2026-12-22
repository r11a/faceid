"""6.11.0: "Use Frigate's setup", per-camera readiness, a walk test that lists every event with its
reason, and a Finish that needs proof. Recognition, association, liveness and thresholds are unchanged."""
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from app import setup_wizard as setup
from app.camera_profiles import CameraProfiles
import test_stream_observation as stream_tests

FRIGATE_INFO = {"camera": "front", "restream": "front", "warnings": [], "used_by_faceid": True}


def ready(profile=None, info=FRIGATE_INFO, view="unvalidated", box=True, proven=False):
    return setup.camera_readiness("front", info, {"observation_source": "snapshots", "role": "entry",
                                                  **(profile or {})}, view, box, proven)


class ReadinessTest(unittest.TestCase):
    def test_fresh_camera_works_on_snapshots_and_is_offered_frigates_stream(self):
        item = ready()
        self.assertEqual((item["path"], item["ready"], item["notes"]), ("snapshots", True, ["snapshot_path"]))
        self.assertEqual(item["proposal"], {"source": "frigate_restream", "restream": "front", "trust": True,
                                            "approve_view": True})
        self.assertTrue(item["door"])

    def test_snapshots_off_blocks_the_snapshot_path(self):
        item = ready(info={**FRIGATE_INFO, "warnings": ["snapshots_disabled"]})
        self.assertEqual(item["blockers"], ["snapshots_disabled"])

    def test_low_resolution_snapshot_hint_ignores_unrelated_or_invalid_sources(self):
        camera = {"min_face_px": 28, "night_min_face_px": 48}
        detect = {"width": 320, "height": 240}
        for override, size in [
            ({"observation_source": "frigate_restream", "event_source": "native"}, detect),
            ({"observation_source": "frigate_restream"}, detect),
            ({"recognition_mode": "continuous", "high_resolution": True}, detect),
            ({}, {"width": 1920, "height": 1080}),
            ({}, {"width": "320", "height": 240}),
            ({}, {"width": 320, "height": None}),
        ]:
            with self.subTest(profile=override, size=size):
                item = ready({**camera, **override}, info={**FRIGATE_INFO, "detect": size})
                self.assertNotIn("snapshot_input", item)

    def test_stream_without_trust_is_blocked(self):
        item = ready({"observation_source": "frigate_restream"}, view="validated")
        self.assertEqual(item["blockers"], ["trust_off"])
        self.assertFalse(item["proposal"]["approve_view"])

    def test_required_liveness_size_remains_visible_on_hd_detect_input(self):
        from app.liveness import MIN_PAD_FACE_PX
        info = {**FRIGATE_INFO, "detect": {"width": 1920, "height": 1080}}
        item = ready({"liveness_mode": "required", "min_face_px": 28, "night_min_face_px": 48}, info)
        self.assertEqual(item["snapshot_input"]["minimum_pad_face_px"], MIN_PAD_FACE_PX)
        self.assertFalse(item["snapshot_input"]["low_resolution"])
        self.assertEqual(item["snapshot_input"]["min_face_px"], 28)
        self.assertNotIn("snapshot_input", ready({"liveness_mode":"local_only", "min_face_px":28}, info))

    def test_stream_without_box_needs_frigate_snapshots(self):
        stream = {"observation_source": "frigate_restream", "trust_local_video_network": True}
        self.assertEqual(ready(stream)["notes"], ["anchor_only"])
        self.assertEqual(ready(stream, info={**FRIGATE_INFO, "warnings": ["snapshots_disabled"]})["blockers"],
                         ["no_association"])
        self.assertEqual(ready(stream, view="validated", box=False)["notes"], ["anchor_only"])  # option off
        done = ready(stream, view="validated")
        self.assertEqual((done["blockers"], done["notes"], done["proposal"]), ([], [], None))

    def test_frigate_problems_block_frigate_woken_cameras(self):
        item = ready(info={**FRIGATE_INFO, "warnings": ["person_not_tracked", "camera_disabled"]})
        self.assertEqual(item["blockers"], ["camera_disabled", "person_not_tracked"])

    def test_faceid_wake_up_needs_no_picture_approval_or_person_tracking(self):
        item = ready({"observation_source": "frigate_restream", "trust_local_video_network": True,
                      "event_source": "native"}, info={**FRIGATE_INFO, "warnings": ["person_not_tracked"]})
        self.assertEqual((item["path"], item["blockers"], item["proposal"]), ("native", [], None))

    def test_no_restream_means_no_proposal(self):
        item = ready(info={**FRIGATE_INFO, "restream": None, "warnings": ["no_restream"]})
        self.assertIsNone(item["proposal"])


class FinishCheckTest(unittest.TestCase):
    people = {"alice": {"count": 3}}

    def test_door_camera_needs_a_matched_walk_test_and_people_need_three_photos(self):
        cameras = [ready(view="validated"), {**ready(), "camera": "yard", "door": False}]
        result = setup.finish_check(cameras, {"alice": {"count": 2}})
        self.assertEqual(result["blockers"], [{"camera": "front", "reason": "walk_test_needed"},
                                              {"camera": None, "reason": "people_needed"}])
        self.assertTrue(setup.finish_check([ready(proven=True)], self.people)["can_finish"])

    def test_without_door_cameras_one_proven_camera_is_enough(self):
        watch = {**ready(), "door": False}
        self.assertEqual(setup.finish_check([watch], self.people)["blockers"],
                         [{"camera": None, "reason": "walk_test_needed"}])
        self.assertTrue(setup.finish_check([{**watch, "proven": True}], self.people)["can_finish"])

    def test_blocked_camera_and_no_camera(self):
        blocked = {**ready(proven=True), "ready": False}
        self.assertIn({"camera": "front", "reason": "camera_not_ready"}, setup.finish_check([blocked], self.people)["blockers"])
        self.assertIn({"camera": None, "reason": "no_camera"}, setup.finish_check([], self.people)["blockers"])


class WalkTestReasonsTest(unittest.TestCase):
    def setUp(self):
        self.now = [1000.0]
        self.test = setup.WalkTest(clock=lambda: self.now[0])
        self.test.start("front", 60)

    def test_failed_event_lists_its_most_frequent_reason_and_does_not_prove_the_camera(self):
        timeline = [{"stage": "trigger_received"}, {"stage": "evidence_reset", "reason": "association_ambiguous"},
                    {"stage": "evidence_reset", "reason": "no_usable_face"},
                    {"stage": "evidence_reset", "reason": "association_ambiguous"}, {"stage": "finished", "reason": "event_ended"}]
        self.test.note_session("e1", "front", "event_ended", timeline, samples=0, required=3)
        self.test.note_outcome("e1", "front", "unknown", 0.0)
        [result] = self.test.status()["results"]
        self.assertEqual({k: result[k] for k in ("reason", "finish_reason", "outcome", "samples", "required")},
                         {"reason": "association_ambiguous", "finish_reason": "event_ended", "outcome": "unknown",
                          "samples": 0, "required": 3})
        self.assertNotIn("matched", result)
        self.assertEqual(self.test.status()["proven"], [])

    def test_trust_off_long_event_and_other_cameras(self):
        self.test.note_session("e3", "front", "local_network_trust_required", [])
        self.test.note_long_event("e4", "front")
        self.test.note_session("e5", "yard", "event_ended", [{"stage": "evidence_reset", "reason": "x"}])
        results = {item["event_id"]: item for item in self.test.status()["results"]}
        self.assertEqual(results["e3"]["finish_reason"], "local_network_trust_required")
        self.assertTrue(results["e4"]["long_event"])
        self.assertNotIn("e5", results)

    def test_faceid_wake_up_without_a_face_check_is_not_listed(self):
        self.test.note_session("native-front-1", "front", "face_left", [{"stage": "trigger_received"}], native=True)
        self.assertEqual(self.test.status()["results"], [])


class SourcesApplyTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.data = Path(self.temp.name)
        setup.SetupState(self.data).initialize(False)
        self.profiles = CameraProfiles(self.data / setup.PROFILES_FILE)
        self.profiles.update("front", min_face_px=40, role="entry", recognition_mode="continuous")
        self.change = {"observation_source": "frigate_restream", "trust_local_video_network": True}

    def test_sets_source_and_trust_only_and_can_be_rolled_back(self):
        before = self.profiles.get("front")
        setup.apply_setup(self.data, self.profiles, {"sources": {"front": self.change}})
        after = self.profiles.get("front")
        self.assertEqual((after["observation_source"], after["trust_local_video_network"], after["recognition_mode"]),
                         ("frigate_restream", True, "event"))
        for key in ("min_face_px", "role", "mode", "liveness_mode", "roi", "require_second_factor"):
            self.assertEqual(after[key], before[key], key)
        setup.rollback(self.data)
        self.assertEqual(self.profiles.get("front"), before)

    def test_anything_else_is_refused(self):
        for change in ({**self.change, "trust_local_video_network": False}, {"observation_source": "frigate_restream"},
                       {**self.change, "observation_source": "direct_rtsp"}, {**self.change, "liveness_mode": "off"}):
            with self.assertRaises(ValueError):
                setup.apply_setup(self.data, self.profiles, {"sources": {"front": change}})


class ReadinessApiTest(unittest.TestCase):
    def setUp(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from app import setup_api
        from app.access1_admin import require_setup_admin
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.data = Path(self.temp.name)
        self.state = setup.SetupState(self.data)
        self.state.initialize(False)
        self.profiles = CameraProfiles(self.data / setup.PROFILES_FILE)
        self.profiles.update("front", min_face_px=40, role="entry")
        config = {"go2rtc": {"streams": {"front": ["rtsp://cam/main"]}},
                  "cameras": {"front": {"detect": {"width": 1280, "height": 720}, "objects": {"track": ["person"]},
                                        "snapshots": {"enabled": True}}}}
        self.frigate = SimpleNamespace(config=Mock(return_value=config), live_url=lambda camera: "rtsp://frigate:8554/front",
                                       restream_overrides={})
        self.geometry = setup.GeometryMonitor(self.data, self.state, self.frigate, self.profiles,
                                              probe=lambda url: {"ok": True, "width": 1920, "height": 1080})
        self.walk = setup.WalkTest()
        self.gallery = SimpleNamespace(persons=lambda: {"alice": {"count": 4}})
        processor = SimpleNamespace(frigate=self.frigate, camera_profiles=self.profiles, setup_geometry=self.geometry,
                                    setup_walk_test=self.walk, box_association=True, camera_enabled=lambda camera: True)
        app = FastAPI()
        setup_api.register(app, {}, None, self.gallery, processor, self.data)
        app.dependency_overrides[require_setup_admin] = lambda: "a" * 32
        self.client = TestClient(app)

    def post(self, path, body):
        return self.client.post(path, json=body, headers={"X-FaceID-Setup": "1"})

    def front(self):
        return self.client.get("/api/setup/readiness").json()["cameras"][0]

    def test_use_frigate_needs_the_trust_tick(self):
        self.assertEqual(self.post("/api/setup/cameras/front/use-frigate", {}).status_code, 400)
        self.assertEqual(self.profiles.get("front")["observation_source"], "snapshots")

    def test_low_resolution_snapshot_hint_uses_detection_size_without_probe_or_changes(self):
        self.profiles.update("front", min_face_px=24, night_min_face_px=48, role="entry",
                             fast_recognition=True, high_resolution=True, liveness_mode="required")
        profile = self.profiles.get("front")
        config = self.frigate.config.return_value["cameras"]["front"]
        before = self.front()
        self.assertEqual(before.pop("snapshot_input"), {
            "width": 1280, "height": 720, "min_face_px": 24, "night_min_face_px": 48,
            "minimum_pad_face_px": 64, "low_resolution": False})
        config["detect"] = {"width": 320, "height": 240}
        with patch.object(setup, "probe_stream") as probe:
            item = self.front()
        probe.assert_not_called()
        self.assertEqual(item.pop("snapshot_input"), {
            "width": 320, "height": 240, "min_face_px": 24, "night_min_face_px": 48,
            "minimum_pad_face_px": 64, "low_resolution": True})
        self.assertEqual(item, before)
        self.assertEqual(self.profiles.get("front"), profile)

    def test_picture_is_not_approved_without_confirmation_or_with_a_different_shape(self):
        with patch.object(setup, "probe_stream", return_value={"ok": True, "width": 2592, "height": 1944}):
            self.assertIsNone(self.post("/api/setup/cameras/front/use-frigate", {"trust": True}).json()["view"])
            # Still unapproved, so the card is offered again: now confirmed, but 4:3 against Frigate's 16:9.
            result = self.post("/api/setup/cameras/front/use-frigate", {"trust": True, "view_confirmed": True}).json()
        self.assertEqual(result["view"], "shape_mismatch")
        self.assertEqual(result["readiness"]["notes"], ["anchor_only"])

    def test_frigate_problem_refuses_the_card(self):
        self.frigate.config.return_value["cameras"]["front"]["objects"]["track"] = ["car"]
        self.assertEqual(self.post("/api/setup/cameras/front/use-frigate", {"trust": True}).status_code, 409)
        self.assertEqual(self.profiles.get("front")["observation_source"], "snapshots")


class StreamWalkTestTest(unittest.TestCase):
    """The unchanged stream pipeline reports each ended session to a running walk test."""
    _base = stream_tests.StreamTests
    setUp, face, frame, trigger = _base.setUp, _base.face, _base.frame, _base.trigger

    def test_trust_off_session_is_listed_with_its_reason(self):
        self.p.setup_walk_test = setup.WalkTest()
        self.p.setup_walk_test.start("front", 60)
        self.profiles.update("front", min_face_px=24, role="entry", trust_local_video_network=False)
        self.trigger()
        [result] = self.p.setup_walk_test.status()["results"]
        self.assertEqual(result["finish_reason"], "local_network_trust_required")

    def test_recognized_session_proves_the_camera_and_a_later_update_is_not_a_long_event(self):
        # 6.12.1: an event that goes on after a recognition is not "longer than the window".
        self.p.setup_walk_test = setup.WalkTest()
        self.p.setup_walk_test.start("front", 60)
        session = self.trigger()
        for n in (1, 2, 3):
            self.frame(n)
        self.assertTrue(session["st"]["done"])
        self.m.finish(session, "event_ended")
        self.assertEqual(self.p.setup_walk_test.status()["proven"], ["front"])
        with self.assertNoLogs("app.stream_observation", "INFO"):
            self.trigger(kind="update")
            self.trigger(kind="update")
        results = {item["event_id"]: item for item in self.p.setup_walk_test.status()["results"]}
        self.assertFalse(results["event-1"].get("long_event"))
        self.assertEqual(results["event-1"]["person"], "Alice")


if __name__ == "__main__":
    unittest.main()
