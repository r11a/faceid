import sys
import os
from functools import partial
from pathlib import Path
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import cv2

from app.engine import FaceEngine, InferenceLock
from app.live_frames import LiveFrameReader


class EngineTests(unittest.TestCase):
    def make_engine(self, get=lambda image: [], model_file="/models/w600k_r50.onnx"):
        # Model loading is external (downloads ~300 MB); test our wrapper boundary.
        session = SimpleNamespace(get_providers=lambda: ["CPUExecutionProvider"])
        model = SimpleNamespace(session=session, model_file=model_file)
        analysis = SimpleNamespace(
            prepare=lambda **kwargs: None, get=get,
            models={"recognition": model},
        )
        with patch.dict(sys.modules, {
            "insightface.app": SimpleNamespace(FaceAnalysis=lambda **kwargs: analysis),
            "onnxruntime": SimpleNamespace(get_available_providers=lambda: ["CPUExecutionProvider"]),
        }):
            return FaceEngine(backend='cpu')

    def test_local_gpu_pair_uses_one_turn_and_tracks_two_independent_calls(self):
        engine = self.make_engine()
        faces = [SimpleNamespace(embedding=None) for _ in range(2)]
        engine.app.models['recognition'].get = lambda img, f: setattr(f, 'embedding', np.ones(3))
        with engine.local_gpu_work():
            result = engine.embed_local_pair(None, faces)
        self.assertEqual(len(result), 2)
        self.assertEqual(result[1]['embedding_scheduler_wait'], 0)
        self.assertEqual(engine._lock.report()['cameras']['-']['confirmation']['calls'], 1)
        self.assertEqual(engine._embedding_calls, 2)
        self.assertFalse(engine._lock.live_activity()['active'])

    def test_diagnostics_report_actual_session_provider_and_model(self):
        with tempfile.TemporaryDirectory() as directory:
            model_file = Path(directory) / "w600k_r50.onnx"
            model_file.write_bytes(b"abc")
            health = self.make_engine(model_file=model_file).health()
        self.assertIn("model_pack", health)
        self.assertEqual(health["model_pack"], "buffalo_l")
        self.assertEqual(health["models"]["recognition"], {
            "file": "w600k_r50.onnx", "providers": ["CPUExecutionProvider"],
            "sha256": "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
        })
        self.assertIn("onnxruntime", health["runtime"])
        self.assertIn("openvino", health["runtime"])
        self.assertIsNone(health["inference"]["p95_ms"])

    def test_stream_duplicates_are_admitted_before_detection(self):
        engine = self.make_engine()
        now = [10.0]
        record = {'sequence': 4, 'generation': 1, 'arrived': 9.8, 'image': np.zeros((2, 2, 3), np.uint8)}
        reader = SimpleNamespace(frame_record=lambda: dict(record))
        with patch('app.engine.time.monotonic', side_effect=lambda: now[0]), \
                patch.object(engine, '_detect_faces', return_value=['face']) as detect:
            rejected, faces = engine.detect_frame_record(reader, admit=lambda frame: False)
            self.assertEqual(rejected['processing_rejected'], 'duplicate_frame')
            self.assertEqual(faces, [])
            detect.assert_not_called()
            admitted, faces = engine.detect_frame_record(reader, admit=lambda frame: True)
        self.assertEqual(faces, ['face'])
        self.assertAlmostEqual(admitted['processing_age_ms'], 200)
        self.assertEqual(admitted['detection_blocked_by'], 'none')
        self.assertEqual(engine.health()['stream_detection']['calls'], 1)
        self.assertEqual(engine.health()['stream_detection']['rejected_frames'], 1)

    def test_stream_freshness_is_measured_at_start_not_after_slow_detection(self):
        engine = self.make_engine()
        now = [10.0]
        record = {'sequence': 4, 'generation': 1, 'arrived': 9.8, 'image': np.zeros((2, 2, 3), np.uint8)}
        def detect(image):
            now[0] += 2.0
            return ['face']
        with patch('app.engine.time.monotonic', side_effect=lambda: now[0]), \
                patch.object(engine, '_detect_faces', side_effect=detect):
            accepted, faces = engine.detect_frame_record(SimpleNamespace(frame_record=lambda: dict(record)))
            stale, _ = engine.detect_frame_record(SimpleNamespace(frame_record=lambda: dict(record)))
        self.assertEqual(faces, ['face'])
        self.assertEqual(accepted['processing_started_monotonic'], 10.0)
        self.assertIsNone(stale)
        self.assertEqual(engine.health()['stream_detection']['unavailable_frames'], 1)

    def test_same_live_frame_reuses_only_unmodified_current_backend_detections(self):
        from insightface.app.common import Face

        engine = self.make_engine()
        reader = LiveFrameReader('rtsp://fixture/door')
        reader.state, reader.generation = 'streaming', 1
        reader.decoded = {'sequence': 4, 'generation': 1, 'arrived': time.monotonic(),
                          'image': np.zeros((2, 2, 3), np.uint8), '_structured': True}

        def detect(_):
            return [Face(bbox=np.array([3, 4, 5, 6]), kps=np.ones((5, 2)), det_score=.95)]

        with patch.object(engine, '_detect_faces', side_effect=detect) as model:
            _, found = engine.detect_frame_record(reader)
            found[0].embedding = 'consumer evidence'
            found[0].bbox[0] = 99
            found[0].kps[0, 0] = 99
            denied, faces = engine.detect_frame_record(reader, admit=lambda _: False)
            self.assertEqual(denied['processing_rejected'], 'duplicate_frame')
            self.assertEqual(faces, [])
            _, reused = engine.detect_frame_record(reader)
            self.assertEqual(reused[0].bbox.tolist(), [3, 4, 5, 6])
            self.assertIsNone(reused[0].embedding)
            self.assertEqual(reused[0].kps[0, 0], 1)
            self.assertEqual(model.call_count, 1)
            engine.backend_generation += 1
            engine.detect_frame_record(reader)
            self.assertEqual(model.call_count, 2)

    def test_stream_selects_latest_frame_only_after_model_wait(self):
        engine = self.make_engine()
        entered, release = threading.Event(), threading.Event()
        record = {'sequence': 1, 'generation': 1, 'arrived': 0, 'image': np.zeros((2, 2, 3), np.uint8)}
        def hold_model():
            with engine.model_work():
                entered.set()
                release.wait(3)
        with patch.object(engine, '_detect_faces', return_value=['face']):
            with ThreadPoolExecutor(max_workers=2) as pool:
                holder = pool.submit(hold_model)
                self.assertTrue(entered.wait(1))
                pending = pool.submit(engine.detect_frame_record, SimpleNamespace(frame_record=lambda: dict(record)))
                try:
                    with engine._lock._condition:
                        self.assertTrue(engine._lock._condition.wait_for(lambda: engine._lock._live_waiters == 1, timeout=1))
                    import time
                    record.update(sequence=2, arrived=time.monotonic())
                finally:
                    release.set()
                holder.result(timeout=3)
                accepted, _ = pending.result(timeout=3)
        self.assertEqual(accepted['sequence'], 2)

    def test_foreground_activity_excludes_background_indexing(self):
        with patch('app.engine.time.monotonic', return_value=10):
            lock = InferenceLock()
        with patch('app.engine.time.monotonic', return_value=20):
            with lock.background_work():
                with lock:
                    self.assertFalse(lock.live_activity()['active'])
            self.assertEqual(lock.live_activity()['last_activity_monotonic'], 10)
            with lock.live_work():
                self.assertTrue(lock.live_activity()['active'])
            self.assertEqual(lock.live_activity()['last_activity_monotonic'], 20)
        with patch('app.engine.time.monotonic', return_value=30):
            with lock:
                self.assertTrue(lock.live_activity()['active'])
        self.assertFalse(lock.live_activity()['active'])
        self.assertEqual(lock.live_activity()['last_activity_monotonic'], 30)

    def test_live_inference_overtakes_waiting_background_work(self):
        entered, release = threading.Event(), threading.Event()
        order = []
        def infer(image):
            order.append(int(image[0, 0, 0]))
            if len(order) == 1:
                entered.set()
                release.wait(3)
            return []
        engine = self.make_engine(infer)
        def background(value):
            with engine.background_work():
                return engine.faces(np.full((2, 2, 3), value, dtype=np.uint8))
        with ThreadPoolExecutor(max_workers=3) as pool:
            first = pool.submit(background, 0)
            try:
                self.assertTrue(entered.wait(1))
                second = pool.submit(background, 2)
                live = pool.submit(engine.faces, np.ones((2, 2, 3), dtype=np.uint8))
                with engine._lock._condition:
                    self.assertTrue(engine._lock._condition.wait_for(lambda: engine._lock._live_waiters == 1, timeout=1))
            finally:
                release.set()
            first.result(timeout=3); second.result(timeout=3); live.result(timeout=3)
        self.assertEqual(order, [0, 1, 2])

    def test_inference_timings_are_bounded_and_errors_propagate(self):
        image = np.zeros((2, 2, 3), dtype=np.uint8)
        engine = self.make_engine()
        clock = iter(value / 1000 for index in range(300) for value in (index * 100, index * 100 + 20))
        with patch("app.engine.time.perf_counter", side_effect=lambda: next(clock)):
            for _ in range(300):
                self.assertEqual(engine.faces(image), [])
        self.assertIn("inference", engine.health())
        metrics = engine.health()["inference"]
        self.assertEqual(metrics["calls"], 300)
        self.assertEqual(metrics["samples"], 256)
        self.assertEqual(metrics["failures"], 0)
        self.assertAlmostEqual(metrics["p50_ms"], 20, places=2)
        self.assertAlmostEqual(metrics["p95_ms"], 20, places=2)
        engine.app.get = lambda image: (_ for _ in ()).throw(ValueError("inference failed"))
        with self.assertRaisesRegex(ValueError, "inference failed"):
            engine.faces(image)
        self.assertEqual(engine.health()["inference"]["calls"], 301)
        self.assertEqual(engine.health()["inference"]["failures"], 1)

    def test_concurrent_calls_remain_serialized_and_health_does_not_wait_for_inference(self):
        entered, release = threading.Event(), threading.Event()
        def infer(image):
            entered.set()
            release.wait(5)
            return []
        engine = self.make_engine(infer)
        with ThreadPoolExecutor(max_workers=2) as pool:
            pending = pool.submit(engine.faces, np.zeros((2, 2, 3), dtype=np.uint8))
            self.assertTrue(entered.wait(2))
            try:
                health = pool.submit(engine.health).result(timeout=2)
                self.assertIn("inference", health)
                self.assertEqual(health["inference"]["calls"], 0)
            finally:
                release.set()
            self.assertEqual(pending.result(timeout=2), [])
        self.assertEqual(engine.health()["inference"]["calls"], 1)


@unittest.skipUnless(os.environ.get("FACEID_ENGINE_MODEL_ROOT"), "requires cached buffalo_l models")
class EnginePackageContractTests(unittest.TestCase):
    def test_intermediate_motion_does_not_accumulate_subpixel_drift(self):
        import insightface
        from app.live_frames import LiveFrameReader
        from app.native_source import _continuous_motion

        image = cv2.imread(str(Path(insightface.__file__).parent / "data/images/t1.jpg"))
        patch = image[252:433, 450:590]
        path = []
        for n in range(13):
            frame = np.full((1080, 1920, 3), 45, np.uint8)
            x, y = 250 + n*49, 475 + round(6*np.sin(n))
            frame[y:y+181, x:x+140] = patch
            path.append((n*.12, LiveFrameReader._motion_preview(frame)))
        start, end = (266, 491, 373, 638), (x+16, y+16, x+123, y+163)
        self.assertEqual(_continuous_motion(path, start, end, frame.shape), 'continuous')
        path[6] = (path[6][0], np.zeros_like(path[6][1]))
        self.assertNotEqual(_continuous_motion(path, start, end, frame.shape), 'continuous')

    def test_small_turning_approach_can_keep_clock_but_not_cross_a_gap(self):
        import insightface
        from app.native_source import _growing_approach

        patch = cv2.imread(str(Path(insightface.__file__).parent / 'data/images/t1.jpg'))[252:433,450:590]
        for first, final, duration in ((35,55,.75), (42,59,.8742), (44,58,.807),
                                       (55,85,1.09), (84,137,.75)):
            path, boxes = [], []
            for i in range(8):
                f = i/7
                frame = np.full((1080,1920,3), 80, np.uint8)
                scale = ((1-f)*first+f*final)/107
                x, y = 330+round(230*f), 260+round(f*65+5*np.sin(f*np.pi*2))
                rotated = cv2.warpAffine(patch,cv2.getRotationMatrix2D((70,90),18*f,1.),
                                         (140,181),borderMode=cv2.BORDER_REFLECT)
                crop = cv2.resize(rotated,None,fx=scale,fy=scale,interpolation=cv2.INTER_AREA)
                frame[y:y+crop.shape[0],x:x+crop.shape[1]] = crop
                boxes.append((x+16*scale,y+16*scale,x+123*scale,y+163*scale))
                path.append((f*duration,LiveFrameReader._motion_preview(frame)))
            args = boxes[0], boxes[-1], frame.shape
            self.assertTrue(_growing_approach(path,*args), (first,final))
            self.assertFalse(_growing_approach(path[:2]+path[6:],*args))
            path[4] = (path[4][0], np.zeros_like(path[4][1]))
            self.assertFalse(_growing_approach(path,*args))

    def test_approach_motion_uses_decoded_previews_and_rejects_discontinuities(self):
        import insightface
        from app.native_source import _growing_approach

        patch = cv2.imread(str(Path(insightface.__file__).parent / "data/images/t1.jpg"))[252:433, 450:590]
        for start, end in ((43, 64), (46, 59)):
            path, boxes = [], []
            for i in range(9):
                f = i/8
                frame = np.full((1080, 1920, 3), 80, np.uint8)
                scale = (start + (end-start)*f) / 107
                x, y = 330 + round(230*f), 260 + round(65*f + 5*np.sin(f*np.pi*2))
                crop = cv2.resize(patch, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
                frame[y:y+crop.shape[0], x:x+crop.shape[1]] = crop
                boxes.append((x+16*scale, y+16*scale, x+123*scale, y+163*scale))
                path.append((f*.78, LiveFrameReader._motion_preview(frame)))
            args = boxes[0], boxes[-1], frame.shape
            self.assertTrue(_growing_approach(path, *args))
            self.assertFalse(_growing_approach(path[:2]+path[6:], *args))
            self.assertFalse(_growing_approach(path, boxes[-1], boxes[0], frame.shape))
            self.assertFalse(_growing_approach(path, boxes[0], (560, 320, 760, 535), frame.shape))
            path[4] = (path[4][0], np.zeros_like(path[4][1]))
            self.assertFalse(_growing_approach(path, *args))

    def test_actual_buffalo_l_inference_preserves_detection_and_embedding_contract(self):
        import insightface
        from insightface.app import FaceAnalysis

        # Explicit opt-in: never download models during the normal test suite.
        root = Path(os.environ["FACEID_ENGINE_MODEL_ROOT"]).resolve()
        if not all((root / "models/buffalo_l" / filename).is_file()
                   for filename in ("det_10g.onnx", "w600k_r50.onnx")):
            self.skipTest("cached buffalo_l detector/recognition models unavailable")
        with patch("insightface.app.FaceAnalysis", partial(FaceAnalysis, root=str(root))):
            engine = FaceEngine(backend="cpu", cpu_threads=2, cpu_allow_spinning=False)
        image = cv2.imread(str(Path(insightface.__file__).parent / "data/images/t1.jpg"))
        faces = engine.faces(image)
        self.assertEqual(len(faces), 6)
        # Baseline from genuine 0.7.3 source, same weights, CPU, 640 px, BGR.
        expected_boxes = np.array([
            [466.0821, 268.6164, 573.58923, 415.5331],
            [745.35284, 338.7414, 845.6634, 479.09033],
            [268.49826, 145.6026, 372.32516, 267.0035],
            [1132.9001, 269.0319, 1227.1696, 397.58008],
            [58.770386, 258.65308, 167.52798, 396.1947],
            [903.15533, 62.836594, 1013.3536, 205.22063],
        ])
        np.testing.assert_allclose([face.bbox for face in faces], expected_boxes, atol=.05, rtol=0)
        for face in faces:
            self.assertEqual(face.normed_embedding.shape, (512,))
            self.assertTrue(np.isfinite(face.normed_embedding).all())
            self.assertAlmostEqual(float(np.linalg.norm(face.normed_embedding)), 1., places=5)
        # The live GPU path changes only decoding. Compare the real 9-head
        # model on CPU against unmodified SCRFD, including empty scales.
        from app.native_openvino import live_detector
        detector = engine.app.det_model
        sparse = live_detector(detector)
        self.assertIsNot(sparse, detector)
        for frame in (image, np.zeros_like(image), image[:, :image.shape[1]//3]):
            reference = detector.detect(frame)
            actual = sparse.detect(frame)
            for expected, got in zip(reference, actual, strict=True):
                np.testing.assert_array_equal(expected, got)
        deferred = engine.detect_faces(image)
        self.assertEqual(len(deferred), 6)
        self.assertTrue(all(face.embedding is None for face in deferred))
        for ordinary, selected in zip(faces, deferred):
            np.testing.assert_allclose(selected.bbox, ordinary.bbox, atol=1e-5, rtol=1e-6)
            np.testing.assert_allclose(selected.kps, ordinary.kps, atol=1e-5, rtol=1e-6)
            self.assertAlmostEqual(float(selected.det_score), float(ordinary.det_score), places=6)
            engine.embed_face(image, selected)
            np.testing.assert_allclose(
                selected.normed_embedding, ordinary.normed_embedding, atol=1e-6, rtol=1e-5,
            )
        self.assertEqual(set(engine.app.models), {"detection", "recognition"})
        self.assertEqual(engine.app.addons, {})
        self.assertEqual(engine.health()["models"]["recognition"]["providers"], ["CPUExecutionProvider"])
        for model in engine.app.models.values():
            self.assertEqual(model.session.get_providers(), ["CPUExecutionProvider"])
            options = model.session.get_session_options()
            self.assertEqual(options.intra_op_num_threads, 2)
            for setting in ("session.intra_op.allow_spinning", "session.inter_op.allow_spinning"):
                self.assertEqual(options.get_session_config_entry(setting), "0")
        self.assertEqual(engine.health()["inference"]["calls"], 2)


if __name__ == "__main__":
    unittest.main()
