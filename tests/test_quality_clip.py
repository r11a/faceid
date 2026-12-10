import unittest
from types import SimpleNamespace

try:
    import cv2
    import numpy as np
    from app.clip_analyzer import ClipAnalyzer
    from app.media_errors import ClipNotReady
    from app.quality import FaceQuality, measure_face_quality
except ImportError:
    cv2 = np = ClipAnalyzer = FaceQuality = measure_face_quality = ClipNotReady = None


@unittest.skipIf(cv2 is None, "OpenCV dependencies are not installed")
class QualityAndTrackingTests(unittest.TestCase):
    def test_clear_front_face_is_usable(self):
        class Face:
            bbox = np.array([20, 20, 100, 100])
            det_score = .95
            kps = np.array([
                [40, 48], [80, 48], [60, 62], [45, 80], [75, 80],
            ])

        image = np.zeros((120, 120, 3), dtype=np.uint8)
        for y in range(20, 100, 4):
            image[y:y + 2, 20:100] = 220
        result = measure_face_quality(
            image, Face(), min_face_px=48, min_quality=.2
        )
        self.assertTrue(result.usable)
        self.assertGreater(result.sharpness, 0)

    def test_track_assignment_separates_dissimilar_faces(self):
        analyzer = ClipAnalyzer(object(), object(), track_similarity=.55)
        tracks = []
        first = np.array([1.0, 0.0], dtype=np.float32)
        similar = np.array([.99, .01], dtype=np.float32)
        similar /= np.linalg.norm(similar)
        other = np.array([0.0, 1.0], dtype=np.float32)
        idx = analyzer._track_for(tracks, first)
        tracks[idx]["embeddings"].append(first)
        self.assertEqual(analyzer._track_for(tracks, similar), 0)
        self.assertEqual(analyzer._track_for(tracks, other), 1)

    def test_missing_clip_is_retryable_not_no_face(self):
        class MissingMedia:
            def clip_path(self, _event_id):
                return None

        analyzer = ClipAnalyzer(object(), object(), media_store=MissingMedia())
        with self.assertRaises(ClipNotReady):
            analyzer.analyze("not-finalised")

    def test_attributed_clip_rejects_bystander_and_ambiguous_frame(self):
        anchor = np.array([1., 0.], dtype=np.float32)
        face = lambda vector: SimpleNamespace(bbox=np.array([5, 5, 85, 85]), det_score=.99,
                                               normed_embedding=np.array(vector, dtype=np.float32))
        frames = [(n, np.full((100, 100, 3), n, np.uint8)) for n in range(3)]
        found = [[face([0., 1.])], [face([1., 0.]), face([.99, .1])], [face([1., 0.])]]
        analyzer = ClipAnalyzer(SimpleNamespace(faces=lambda img: found[img[0, 0, 0]]), None,
            min_quality=0, frame_distributor=SimpleNamespace(frames=lambda *args, **kwargs: frames))
        samples = analyzer.analyze('event', anchor, subject_only=True)
        self.assertEqual([s.frame_index for s in samples], [2])
