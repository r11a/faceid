import tempfile
import unittest
import json
from pathlib import Path

import numpy as np

from app.access_control import AccessControl
from app.liveness import LivenessDetector
from app.migrations import run_migrations


class ProductV5Tests(unittest.TestCase):
    class _FakeSession:
        def __init__(self, logits):
            self.logits = np.asarray([logits], dtype=np.float32)
            self.tensor = None

        def get_inputs(self):
            return [type("Input", (), {"name": "input"})()]

        def run(self, _outputs, inputs):
            self.tensor = inputs["input"]
            return [self.logits]

    def test_migration_is_backed_up_and_idempotent(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "settings.json").write_text("{}", encoding="utf-8")
            first = run_migrations(root)
            self.assertTrue(first["changed"])
            self.assertTrue(Path(first["backup"]).is_file())
            second = run_migrations(root)
            self.assertFalse(second["changed"])
            self.assertEqual(second["to"], 5)

    def test_access_policy_is_safe_by_default_and_role_ready(self):
        with tempfile.TemporaryDirectory() as folder:
            service = AccessControl(Path(folder) / "access.json", enabled=False)
            session = service.session(None)
            self.assertEqual(session["role"], "admin")
            self.assertFalse(session["enforced"])
            self.assertTrue(service.allowed(session, path="/api/settings", method="POST"))

            user_id = "a" * 32
            service.path.write_text(json.dumps({"enabled":True, "assignments": {user_id: "viewer"}}), encoding="utf-8")
            service.accounts.get = lambda: {user_id: {"name":"Ronen", "is_admin":False}}
            viewer = service.session(user_id)
            self.assertEqual(viewer["role"], "viewer")
            self.assertNotIn("settings", viewer["tabs"])
            self.assertFalse(service.allowed(
                viewer, path="/api/persons/alice", method="DELETE"
            ))

    def test_liveness_consensus_requires_consecutive_live_frames(self):
        detector = LivenessDetector(enabled=True, required_frames=3)
        pending = detector.consensus([
            {"state": "live", "live": True, "score": .8},
            {"state": "live", "live": True, "score": .9},
        ])
        self.assertFalse(pending["confirmed"])
        confirmed = detector.consensus([
            {"state": "spoof", "live": False, "score": .2},
            {"state": "live", "live": True, "score": .8},
            {"state": "live", "live": True, "score": .9},
            {"state": "live", "live": True, "score": 1.0},
        ])
        self.assertTrue(confirmed["confirmed"])

    def test_liveness_rejects_tiny_face_before_inference(self):
        detector = LivenessDetector(enabled=True)
        face = type("Face", (), {"bbox": np.asarray([10, 10, 50, 50])})()
        result = detector.analyze(np.zeros((100, 100, 3), dtype=np.uint8), face)
        self.assertEqual(result["state"], "insufficient")
        self.assertIsNone(result["live"])

    def test_liveness_inference_converts_bgr_to_rgb_and_exposes_probability(self):
        detector = LivenessDetector(enabled=True, threshold=.5)
        detector._session = self._FakeSession([2.0, -1.0])
        face = type("Face", (), {"bbox": np.asarray([20, 20, 100, 100])})()
        image = np.zeros((120, 120, 3), dtype=np.uint8)
        image[:, :, 2] = 255  # red in OpenCV BGR representation

        result = detector.analyze(image, face)

        self.assertTrue(result["live"])
        self.assertGreater(result["score"], .9)
        self.assertEqual(detector._session.tensor.shape, (1, 3, 128, 128))
        self.assertGreater(detector._session.tensor[0, 0].mean(), .9)
        self.assertLess(detector._session.tensor[0, 2].mean(), .1)

    def test_liveness_rejects_invalid_thresholds_before_loading_model(self):
        for threshold in (-.01, 1.01, float('-inf'), float('inf'), float('nan')):
            with self.subTest(threshold=threshold), self.assertRaises(ValueError):
                LivenessDetector(threshold=threshold)
        for threshold in (0, .5, 1):
            self.assertEqual(LivenessDetector(threshold=threshold).threshold, threshold)

    def test_liveness_invalid_bbox_fails_closed_without_inference(self):
        image = np.zeros((128, 128, 3), dtype=np.uint8)
        for bbox in ([float('nan'), 20, 100, 100], [20, 20, float('inf'), 100],
                     [20, 20, 100], [100, 20, 20, 100], [20, 20, 20, 100]):
            with self.subTest(bbox=bbox):
                detector = LivenessDetector()
                detector._session = self._FakeSession([2., -1.])
                face = type('Face', (), {'bbox': np.asarray(bbox)})()
                result = detector.analyze(image, face)
                self.assertEqual(result['state'], 'unavailable')
                self.assertIsNone(result['live'])
                self.assertIsNone(detector._session.tensor)
                self.assertTrue(detector.last_error)

    def test_liveness_minimum_size_counts_visible_pixels_before_reflection(self):
        image = np.zeros((128, 128, 3), dtype=np.uint8)
        for bbox in ([-37, 20, 63, 120], [65, 20, 165, 120],
                     [20, -37, 120, 63], [20, 65, 120, 165]):
            with self.subTest(bbox=bbox):
                detector = LivenessDetector()
                detector._session = self._FakeSession([2., -1.])
                face = type('Face', (), {'bbox': np.asarray(bbox)})()
                result = detector.analyze(image, face)
                self.assertEqual(result['state'], 'insufficient')
                self.assertEqual(result['face_px'], 63)
                self.assertIsNone(result['live'])
                self.assertIsNone(detector._session.tensor)

    def test_liveness_edge_crop_with_64_visible_pixels_keeps_normal_inference(self):
        detector = LivenessDetector()
        detector._session = self._FakeSession([2., -1.])
        face = type('Face', (), {'bbox': np.asarray([-36, 20, 64, 120])})()
        result = detector.analyze(np.zeros((128, 128, 3), dtype=np.uint8), face)
        self.assertEqual(result['state'], 'live')
        self.assertEqual(result['face_px'], 64)


if __name__ == "__main__":
    unittest.main()
