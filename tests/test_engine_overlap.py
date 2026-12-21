"""7.8.0. Exercise the real scheduler, with deterministic fake model calls."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock

import numpy as np

from app.engine import FaceEngine, InferenceLock
from app.native_openvino import NativeSession, prepare_overlap
from app.resources import camera_tag


class OverlapTests(TestCase):
    def test_only_distinct_tagged_detector_and_embedding_can_pair(self):
        lock = InferenceLock()
        with camera_tag("A"), lock("detect"):
            self.assertFalse(lock.report()["overlap"]["enabled"])
        lock._overlap = True
        entered, release = Event(), Event()

        def embedder():
            with camera_tag("B"), lock.local_gpu_work(pending=True), lock("embed"):
                entered.set()
                self.assertTrue(release.wait(3))

        with ThreadPoolExecutor(1) as pool:
            with camera_tag("A"), lock.wakeup_work(), lock("detect"):
                job = pool.submit(embedder)
                try:
                    self.assertTrue(entered.wait(3))
                    self.assertEqual(lock.report()["overlap"], {"enabled": True, "pairs": 1, "active": True})
                    self.assertTrue(lock.live_activity()["active"])
                finally:
                    release.set()
                job.result(timeout=3)
                self.assertTrue(lock.live_activity()["active"])
                self.assertFalse(lock.report()["overlap"]["active"])
        self.assertFalse(lock.live_activity()["active"])
        self.assertEqual(lock.report()["cameras"]["B"]["confirmation"]["calls"], 1)

    def test_no_same_camera_same_model_or_background_and_no_priority_bypass(self):
        lock = InferenceLock()
        lock._overlap = True
        with camera_tag("A"), lock("embed"):
            with lock._condition:
                for lane, camera in (("embed", "B"), ("detect", "A"), (None, "B")):
                    lock._queue[1] = dict(kind="recognition", arrived=1, lane=lane, camera=camera)
                    lock._queue[2] = dict(kind="recognition", arrived=1, lane="detect", camera="B")
                    self.assertIsNone(lock._next(1))
                    del lock._queue[1]
                    self.assertEqual(lock._next(1), 2)
                    lock._queue.clear()
        with camera_tag("B"), lock.background_work(), lock("embed"):
            self.assertIsNone(lock._local.holder["lane"])
        with camera_tag("A"), lock.operation("anchor"), lock("detect"):
            self.assertIsNone(lock._local.holder["lane"])
        for name in ("faces", "liveness", None):
            with camera_tag("A"), lock(name):
                self.assertIsNone(lock._local.holder["lane"])
        with lock("embed"):
            self.assertIsNone(lock._local.holder["lane"])

    def test_fault_drains_and_rejects_other_output_before_replacing_sessions(self):
        engine = FaceEngine.__new__(FaceEngine)
        engine._lock = lock = InferenceLock()
        lock._overlap = True
        engine.native_device, engine.native_precision = "GPU.0", "f16"
        engine.backend_generation, engine._native_cpu_devices = 0, ()
        engine.app = SimpleNamespace(models={"detection": SimpleNamespace(session=Mock()),
                                             "recognition": SimpleNamespace(session=Mock())})
        engine._select_native = Mock()
        engine._restore_onnx_copies = Mock()
        for both_failed in (False, True):
            engine.native_device, engine.native_precision = "GPU.0", "f16"
            engine.backend_generation = 0
            engine._select_native.reset_mock()
            engine._restore_onnx_copies.reset_mock()
            lock._overlap = True
            ready = Barrier(2, timeout=3)
            drained = Event()

            def other_call():
                with camera_tag("B"), lock("embed"):
                    ready.wait()
                    with lock._condition:
                        self.assertTrue(lock._condition.wait_for(
                            lambda: lock._local.holder.get("cancelled"), timeout=2))
                    engine._select_native.assert_not_called()
                    engine._restore_onnx_copies.assert_not_called()
                    drained.set()
                    if both_failed:
                        engine._native_failed()
                        raise ValueError("secondary failure")

            with ThreadPoolExecutor(1) as pool:
                with camera_tag("A"), lock("detect"):
                    job = pool.submit(other_call)
                    ready.wait()
                    engine._native_failed()
                    self.assertTrue(drained.is_set())
                with self.assertRaisesRegex(ValueError if both_failed else RuntimeError,
                                            "secondary failure" if both_failed else "backend_changed"):
                    job.result(timeout=3)
            engine._select_native.assert_called_once_with(("GPU.0",), precision="f32")
            engine._restore_onnx_copies.assert_called_once_with()
            self.assertEqual(engine.backend_generation, 2)
            self.assertFalse(lock._busy)
            self.assertFalse(lock.report()["overlap"]["enabled"])

    def test_live_io_owns_only_its_reservations_and_restores_on_errors(self):
        lock = InferenceLock()

        def second_camera():
            with lock.live_io():
                self.assertEqual(lock._live_reservations, 2)
            with lock.live_work(), lock.live_io():
                self.assertEqual(lock._live_reservations, 2)

        with lock.live_work(), lock.live_work():
            with ThreadPoolExecutor(1) as pool:
                pool.submit(second_camera).result(timeout=3)
            with self.assertRaisesRegex(ValueError, "network"):
                with lock.live_io(), lock.live_io():
                    self.assertEqual(lock._live_reservations, 0)
                    self.assertTrue(lock.live_activity()["active"])
                    with lock.wakeup_work(), lock("detect"):
                        self.assertTrue(lock._busy_live)
                    with lock.live_work():
                        self.assertEqual(lock._live_reservations, 1)
                    with self.assertRaises(TimeoutError):
                        with lock.background_work(timeout=.01), lock("faces"):
                            self.fail("background overtook live work")
                    raise ValueError("network")
            self.assertEqual(lock._live_reservations, 2)
        self.assertEqual((lock._live_io, lock._live_reservations), (0, 0))
        self.assertFalse(lock.live_activity()["active"])


class NativePairTests(TestCase):
    def pair(self):
        self.requests = []
        self.models = {}
        for task in ("detection", "recognition"):
            session = NativeSession.__new__(NativeSession)
            session.precision, session.fixed_single, session.device = "f16", True, "GPU.0"
            session.input, session.output_ports, session.static_shape = "in", {"out": "out"}, (1, 3, 2, 2)
            session.inputs = [SimpleNamespace(name="in")]
            session.outputs = [SimpleNamespace(name="out")]
            session.request, session.async_mode, session.on_failure = None, False, Mock()
            req = Mock()
            req.infer.return_value = {"out": np.array([1.])}
            req.results = {"out": np.array([1.])}
            session.compiled = SimpleNamespace(create_infer_request=lambda r=req: r)
            self.requests.append(req)
            self.models[task] = SimpleNamespace(session=session)

    def test_both_requests_are_awaited_owned_and_checked(self):
        self.pair()
        self.assertTrue(prepare_overlap(self.models))
        session = self.models["recognition"].session
        feed = {"in": np.zeros(session.static_shape)}
        first = session.run(None, feed)
        self.requests[1].results["out"][0] = np.nan
        self.assertEqual(first[0][0], 1.)
        with self.assertRaises(FloatingPointError):
            session.run(None, feed)
        session.on_failure.assert_called_once_with()
        self.assertEqual(self.requests[1].wait.call_count, 3)

    def test_partial_launch_failure_drains_detector_and_retains_serial_adapter(self):
        self.pair()
        self.requests[1].start_async.side_effect = RuntimeError("no async")
        self.assertFalse(prepare_overlap(self.models))
        self.requests[0].wait.assert_called_once()
        for model in self.models.values():
            self.assertFalse(model.session.async_mode)
            self.assertIsNone(model.session.request)
            model.session.on_failure.assert_not_called()

    def test_ineligible_or_mismatched_session_never_enables_overlap(self):
        for name, value in (("device", "GPU.1"), ("precision", "f32"), ("device", "CPU"),
                            ("static_shape", None), ("fixed_single", False)):
            self.pair()
            setattr(self.models["recognition"].session, name, value)
            self.assertFalse(prepare_overlap(self.models))
        self.pair()
        self.requests[1].results["out"][0] = 2.
        self.assertFalse(prepare_overlap(self.models))
        self.assertFalse(self.models["detection"].session.async_mode)
        self.requests[1].infer.return_value["out"][0] = np.inf
        self.requests[1].results["out"][0] = np.inf
        self.assertFalse(prepare_overlap(self.models))
