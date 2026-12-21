"""7.2.0: backend pieces for the new screens (thumbnails are in test_image_delivery)."""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from app.camera_profiles import CameraProfiles
from app.setup_wizard import WalkTest, WalkTestConflict


class WalkStopIdentityTests(unittest.TestCase):
    def test_a_named_stop_ends_only_the_test_it_names(self):
        now = [1000.0]
        walk = WalkTest(clock=lambda: now[0])
        started = walk.start("front", 60)["started_at"]
        with self.assertRaises(WalkTestConflict):
            walk.stop("front", started - 1)        # a stale tab
        with self.assertRaises(WalkTestConflict):
            walk.stop("garage", started)
        self.assertTrue(walk.active("front"))
        self.assertFalse(walk.stop("front", started)["active"])


class SetupRouteTests(unittest.TestCase):
    def setUp(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from app import setup_api
        from app.access1_admin import require_setup_admin
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.profiles = CameraProfiles(root / "camera_profiles.json")
        self.profiles.update("front", min_face_px=40, role="intercom", mode="intercom",
                             observation_source="frigate_restream", trust_local_video_network=True)
        self.walk = WalkTest()
        processor = SimpleNamespace(frigate=SimpleNamespace(config=Mock(return_value={"cameras": {"front": {}, "garage": {}}})),
                                    camera_profiles=self.profiles, setup_walk_test=self.walk)
        app = FastAPI()
        setup_api.register(app, {}, None, None, processor, root)
        app.dependency_overrides[require_setup_admin] = lambda: "a" * 32
        self.client = TestClient(app)

    def post(self, path, body):
        return self.client.post(path, json=body, headers={"X-FaceID-Setup": "1"})

    def test_role_only_save_keeps_the_mode_and_everything_else(self):
        before = self.profiles.get("front")
        response = self.post("/api/setup/cameras/front/role", {"role": "entry"})
        self.assertEqual(response.status_code, 200)
        after = self.profiles.get("front")
        self.assertEqual(after["role"], "entry")
        self.assertEqual(after["mode"], "intercom")                  # an intercom stays an intercom
        for key in ("liveness_mode", "observation_source", "trust_local_video_network", "min_face_px",
                    "high_resolution", "require_second_factor"):
            self.assertEqual(after[key], before[key], key)

    def test_role_route_rejects_unknown_roles_and_cameras(self):
        self.assertEqual(self.post("/api/setup/cameras/front/role", {"role": "owner"}).status_code, 400)
        self.assertEqual(self.post("/api/setup/cameras/nowhere/role", {"role": "entry"}).status_code, 404)

    def test_walk_stop_route_answers_409_for_another_test(self):
        started = self.post("/api/setup/walk-test", {"camera": "front", "seconds": 60}).json()["started_at"]
        response = self.post("/api/setup/walk-test/stop", {"camera": "front", "started_at": started - 5})
        self.assertEqual(response.status_code, 409)
        self.assertTrue(self.walk.active("front"))
        self.assertFalse(self.post("/api/setup/walk-test/stop", {"camera": "front", "started_at": started}).json()["active"])


if __name__ == "__main__":
    unittest.main()
