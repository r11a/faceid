# Regression coverage adapted from the supplied Claude 7.3.1 package.
import gc, sys, tempfile, threading, time, unittest, weakref
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock, patch
import numpy as np
from app import engine as engine_module
from app.engine import FaceEngine, InferenceLock
from app.native_openvino import NativeSession, prepare_sessions
from app.resources import camera_tag
import app.native_openvino as native
N100_GPU = ("FP32", "FP16")
NVIDIA_OPENCL = ("FP32",)
def gpu_precision(*args, **kwargs): return native.gpu_precision(*args, **kwargs)
class FakeCore:
    def __init__(self, capabilities=N100_GPU):
        self.capabilities = list(capabilities)
        self.properties = {}

    def get_property(self, device, name):
        assert (device, name) == ("GPU", "OPTIMIZATION_CAPABILITIES")
        return self.capabilities

    def set_property(self, values):
        self.properties.update(values)

class PrecisionTests(unittest.TestCase):
    def test_f16_only_where_the_gpu_lists_fp16(self):
        self.assertEqual(gpu_precision(FakeCore()), "f16")
        self.assertEqual(gpu_precision(FakeCore(NVIDIA_OPENCL)), "f32")
        self.assertEqual(gpu_precision(FakeCore(), "f32"), "f32")
        broken = SimpleNamespace(get_property=Mock(side_effect=RuntimeError("no GPU")))
        self.assertEqual(gpu_precision(broken), "f32")

    def prepare(self, device, core, **kwargs):
        created = []

        class FakeSession:
            def __init__(self, core, model, device, shape, config):
                created.append((device, shape, dict(config)))
                self.inputs = [SimpleNamespace(name="x")]

            def run(self, names, feed):
                return [np.ones(3, np.float32)]

        models = {"detection": SimpleNamespace(), "recognition": SimpleNamespace(input_size=(112, 112))}
        with tempfile.TemporaryDirectory() as cache, \
                patch.dict(sys.modules, {"openvino": SimpleNamespace(Core=lambda: core)}), \
                patch("app.native_openvino.NativeSession", FakeSession):
            prepare_sessions(models, device, 640, cache, **kwargs)
            self.assertEqual(core.properties.get("CACHE_DIR") == cache, device == "GPU")
        return created

    def test_gpu_sessions_get_the_chosen_precision(self):
        f16 = {"INFERENCE_PRECISION_HINT": "f16", "GPU_QUEUE_THROTTLE": "LOW"}
        self.assertEqual(self.prepare("GPU", FakeCore(), precision="f16"), [
            ("GPU", (1, 3, 640, 640), f16), ("GPU", (1, 3, 112, 112), f16)])
        for core, setting in ((FakeCore(NVIDIA_OPENCL), "f16"), (FakeCore(), "f32")):
            created = self.prepare("GPU", core, precision=setting)
            self.assertEqual([config for _, _, config in created], [
                {"INFERENCE_PRECISION_HINT": "f32", "GPU_QUEUE_THROTTLE": "LOW"}] * 2)

    def test_cpu_sessions_are_unchanged(self):
        self.assertEqual([config for _, _, config in self.prepare("CPU", FakeCore(), cpu_threads=2)],
                         [{"INFERENCE_NUM_THREADS": 2}] * 2)
        self.assertEqual([config for _, _, config in self.prepare("CPU", FakeCore())], [{}, {}])

class Compiled:
    def __init__(self, output):
        self.output_value = output
        self.configs = []

    def get_property(self, name):
        return ["GPU.0"]

    def input(self, name):
        return name

    def output(self, name):
        return name

    def __call__(self, inputs):
        return {"683": self.output_value}

class OnnxSession:
    def __init__(self, path="model.onnx"):
        self.path = path

    def get_inputs(self):
        return [SimpleNamespace(name="input.1", shape=[1, 3, 112, 112])]

    def get_outputs(self):
        return [SimpleNamespace(name="683")]

    def get_providers(self):
        return ["CPUExecutionProvider"]

class NativeSessionTests(unittest.TestCase):
    def session(self, output, config=None):
        compiled = Compiled(output)
        core = SimpleNamespace(read_model=lambda path: Mock(),
                               compile_model=lambda graph, device, cfg: compiled.configs.append(cfg) or compiled)
        source = OnnxSession()
        model = SimpleNamespace(model_file="w600k.onnx", session=source)
        native = NativeSession(core, model, "GPU", (1, 3, 112, 112), config)
        return native, compiled, model, weakref.ref(source)

    def test_keeps_names_and_precision_but_not_the_onnx_session(self):
        native, compiled, model, source = self.session(np.ones((1, 4), np.float32), {"INFERENCE_PRECISION_HINT": "f16"})
        self.assertEqual((native.precision, native.device), ("f16", "GPU.0"))
        self.assertEqual(compiled.configs[0]["INFERENCE_PRECISION_HINT"], "f16")
        self.assertEqual([item.name for item in native.get_inputs()], ["input.1"])
        model.session = native
        gc.collect()
        self.assertIsNone(source())  # the ONNX Runtime copy can be released
        self.assertEqual(self.session(np.ones((1, 4), np.float32))[0].precision, "f32")

    def test_non_finite_output_is_a_failure(self):
        for bad in (np.nan, np.inf):
            native, *_ = self.session(np.array([[1.0, bad]], np.float32))
            native.on_failure = Mock()
            with self.assertRaises(FloatingPointError):
                native.run(None, {"input.1": np.zeros((1, 3, 112, 112), np.float32)})
            native.on_failure.assert_called_once_with()

def wait_for(condition, timeout=2.0):
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError('condition not reached')
        time.sleep(0.002)

class SchedulerTest(unittest.TestCase):

    def hold(self, lock, held, release, camera='-'):
        with camera_tag(camera), lock('detect'):
            held.set()
            release.wait(3)

    def test_overdue_confirmation_keeps_its_own_embedding_then_yields_to_scan(self):
        lock = InferenceLock()
        lock._queue[10] = dict(kind='wakeup', arrived=time.perf_counter()-1, blocked={})
        with lock.local_gpu_work(continuity_in=0, pending=True):
            with lock('detect'):
                lock.expect_embedding()
            now = time.perf_counter()
            lock._queue[11] = dict(kind='confirmation', arrived=now, pair=lock._local.trial, pending=True)
            self.assertEqual(lock._next(now), 11)
            lock._queue.pop(11)
            with lock('embed'):
                pass
            self.assertEqual(lock._next(time.perf_counter()), 10)
            lock._queue.clear()

    def test_motion_moves_ahead_of_only_an_ordinary_fresh_scan(self):
        lock = InferenceLock()
        lock._queue = {1: dict(kind='wakeup', arrived=10.),
                       2: dict(kind='wakeup', arrived=10.1, motion=True)}
        self.assertEqual(lock._next(10.2), 2)
        self.assertEqual(lock._next(10.31), 1)
        lock._queue[1]['deferred'] = True
        self.assertEqual(lock._next(10.2), 1)
        lock._queue[3] = dict(kind='recognition', arrived=10.15)
        self.assertEqual(lock._next(10.2), 3)

    def test_pending_deadlines_order_fresh_votes_without_bypassing_deferred_scan(self):
        lock = InferenceLock()
        lock._queue = {1: dict(kind='confirmation', arrived=10., pending=True, urgent_at=10.9),
                       2: dict(kind='confirmation', arrived=10.1, pending=True, urgent_at=10.5),
                       3: dict(kind='confirmation', arrived=10.2, pending=True, speculative=True)}
        self.assertEqual(lock._next(10.3), 2)
        lock._queue[4] = dict(kind='wakeup', arrived=10., deferred=True)
        self.assertEqual(lock._next(10.35), 4)

    def test_deferred_real_vote_precedes_deferred_speculation_only(self):
        lock = InferenceLock()
        lock._queue = {1: dict(kind='confirmation', arrived=10., pending=True, speculative=True, deferred=True),
                       2: dict(kind='confirmation', arrived=10.1, pending=True, deferred=True)}
        self.assertEqual(lock._next(10.2), 2)
        lock._queue[2]['deferred'] = False
        self.assertEqual(lock._next(10.2), 1)

    def test_continuity_deadline_can_precede_a_scan_only_once(self):
        lock = InferenceLock()
        lock._queue = {1: dict(kind='wakeup', arrived=10.),
                       2: dict(kind='confirmation', arrived=10.2, urgent_at=10.5)}
        self.assertEqual(lock._next(10.4), 1)
        self.assertEqual(lock._next(10.51), 2)
        lock._queue[1]['deferred'] = True
        self.assertEqual(lock._next(10.52), 1)

    def test_real_pending_vote_advances_once_but_not_past_continuity_or_deferred_work(self):
        lock = InferenceLock()
        lock._queue = {1: dict(kind='wakeup', arrived=10.),
                       2: dict(kind='confirmation', arrived=10.2, urgent_at=10.6),
                       3: dict(kind='confirmation', arrived=10.3, pending=True),
                       4: dict(kind='confirmation', arrived=10.4, pending=True)}
        self.assertEqual(lock._next(10.5), 3)
        self.assertEqual(lock._next(10.7), 2)
        lock._queue[1]['deferred'] = True
        self.assertEqual(lock._next(10.7), 1)

    def test_real_confirmation_beats_speculative_clear_face_with_fairness(self):
        lock = InferenceLock()
        lock._queue = {1: dict(kind='confirmation', arrived=10., pending=True, speculative=True),
                       2: dict(kind='confirmation', arrived=10.1, pending=True),
                       3: dict(kind='confirmation', arrived=10.2, urgent_at=10.5)}
        self.assertEqual(lock._next(10.3), 2)
        self.assertEqual(lock._next(10.6), 3)
        lock._queue[1]['deferred'] = True
        self.assertEqual(lock._next(10.6), 1)

    def test_first_quality_preference_stays_in_local_turn(self):
        lock = InferenceLock()
        lock.prefer_local_embedding()
        self.assertFalse(getattr(lock._local, 'pending', False))
        with lock.local_gpu_work():
            lock.prefer_local_embedding()
            self.assertTrue(lock._local.pending)
            with lock('embed'):
                pass
        with lock.local_gpu_work():
            self.assertFalse(lock._local.pending)

    def test_routine_scan_cannot_reserve_embed_over_pending_vote(self):
        lock = InferenceLock()
        with lock.local_gpu_work():
            with lock('detect'):
                lock._queue = {10: dict(kind='confirmation', pending=True,
                                        arrived=time.perf_counter(), blocked={})}
                lock.expect_embedding()
            self.assertIsNone(lock._handoff)
            self.assertEqual(lock._next(time.perf_counter()), 10)
            lock._queue.clear()

    def test_followup_and_embedding_share_only_one_turn_and_release_on_exit(self):
        lock = InferenceLock()
        with lock.local_gpu_work(pending=True):
            with lock('detect'):
                lock._queue = {10: dict(kind='wakeup', arrived=time.perf_counter()-1, blocked={})}
                lock.expect_embedding()
            self.assertTrue(lock._queue[10]['deferred'])
            with lock('embed'):
                pass
            self.assertEqual(lock._next(time.perf_counter()), 10)
            lock._queue.clear()
        self.assertFalse(lock._local.pending)
        self.assertIsNone(lock._handoff)

    def test_confirmation_precedence_is_bounded_and_fifo(self):
        lock = InferenceLock()
        lock._queue = {i: dict(kind=kind, arrived=10.) for i,kind in enumerate(
            ('recognition', 'wakeup', 'confirmation', 'confirmation'))}
        self.assertEqual(lock._next(10.01), 2)
        self.assertEqual(lock._next(10.25), 0)
        self.assertEqual(lock._next(10.31), 1)

    def test_only_matching_embed_can_finish_a_turn_before_overdue_scans(self):
        lock = InferenceLock(wakeup_max_wait=.01)
        with lock.local_gpu_work():
            with lock('detect'):
                start = time.perf_counter()
                lock._queue = {10: dict(kind='wakeup', arrived=start-1, blocked={}),
                               11: dict(kind='confirmation', arrived=start, blocked={})}
                lock.expect_embedding()
            now = lock._handoff[1] - .001
            self.assertIsNone(lock._next(now))
            lock._queue[12] = dict(kind='confirmation', arrived=now, pair=object())
            self.assertIsNone(lock._next(now))
            lock._queue[12]['pair'] = lock._local.trial
            self.assertEqual(lock._next(now), 12)
            self.assertEqual(lock._next(now+.01), 10)
            lock._queue.clear()

    def test_motion_does_not_charge_fairness_to_a_scan_that_arrived_later(self):
        lock = InferenceLock(wakeup_max_wait=5)
        now = time.perf_counter()
        lock._queue[-1] = dict(kind='wakeup', arrived=now, blocked={})
        with lock.local_gpu_work(motion=True), lock.wakeup_work(), lock('detect'):
            lock._queue[1] = dict(kind='wakeup', arrived=time.perf_counter(), blocked={})
        self.assertEqual(lock._next(now + 6), -1)
        lock._queue.pop(-1)
        lock._queue[2] = dict(kind='confirmation', arrived=now, pending=True)
        self.assertEqual(lock._next(now + 6), 2)

    def test_motion_is_a_one_turn_hint_in_the_actual_queue(self):
        lock = InferenceLock(wakeup_max_wait=2)
        order = []

        def scan(camera, motion):
            with camera_tag(camera), lock.local_gpu_work(motion=motion), lock.wakeup_work(), lock('detect'):
                order.append(camera)

        with ThreadPoolExecutor(3) as pool:
            with lock('detect'):
                idle = pool.submit(scan, 'idle', False)
                wait_for(lambda: len(lock._queue) == 1)
                first = pool.submit(scan, 'first', True)
                wait_for(lambda: len(lock._queue) == 2)
                second = pool.submit(scan, 'second', True)
                wait_for(lambda: len(lock._queue) == 3)
            for future in (idle, first, second):
                future.result(timeout=3)
        self.assertEqual(order, ['first', 'idle', 'second'])

    def test_queued_scan_cannot_be_deferred_by_two_consecutive_pairs(self):
        lock = InferenceLock()
        with lock.local_gpu_work():
            with lock('detect'):
                lock._queue = {10: dict(kind='wakeup', arrived=time.perf_counter(), blocked={})}
                lock.expect_embedding()
            with lock('embed'):
                pass
            with lock('detect'):
                lock.expect_embedding()
            self.assertIsNone(lock._handoff)
            self.assertEqual(lock._next(time.perf_counter()+1), 10)
            lock._queue.clear()

    def test_detector_handoff_expires_and_releases_on_error(self):
        lock = InferenceLock()
        with self.assertRaisesRegex(ValueError, "stop"):
            with lock.local_gpu_work():
                with lock.wakeup_work(), lock('detect'):
                    lock.expect_embedding()
                now = time.perf_counter()
                lock._queue = {3: dict(kind='wakeup', arrived=now)}
                self.assertIsNone(lock._next(now))
                self.assertEqual(lock._next(now + 0.05), 3)
                raise ValueError("stop")
        self.assertEqual(lock._next(now), 3)
        lock._queue.clear()
        self.assertEqual(lock._kind(), 'recognition')

    def test_active_gpu_identity_precedes_idle_camera_without_stalling_it(self):
        lock = InferenceLock(wakeup_max_wait=1)
        order = []
        def wake():
            with lock.wakeup_work(), lock('detect'):
                order.append("idle")
        with ThreadPoolExecutor(1) as pool, patch.object(engine_module, 'EMBED_HANDOFF', 1):
            with lock.local_gpu_work():
                with lock.wakeup_work(), lock('detect'):
                    waiting = pool.submit(wake)
                    wait_for(lambda: len(lock._queue) == 1)
                    lock.expect_embedding()
                with lock('embed'):
                    order.append("identity")
            waiting.result(timeout=2)
        self.assertEqual(order, ['identity', 'idle'])
        self.assertFalse(lock.live_activity()['active'])
        self.assertEqual(lock.report()['cameras']['-']['confirmation']['calls'], 1)

    def test_recognition_goes_before_a_waiting_wakeup_check(self):
        lock = InferenceLock(wakeup_max_wait=5)
        held, release, order = (threading.Event(), threading.Event(), [])

        def wakeup():
            with lock.wakeup_work(), lock('detect'):
                order.append('wakeup')

        def recognition():
            with lock('detect'):
                order.append('recognition')
        with ThreadPoolExecutor(3) as pool:
            first = pool.submit(self.hold, lock, held, release)
            self.assertTrue(held.wait(1))
            checks = pool.submit(wakeup)
            wait_for(lambda: len(lock._queue) == 1)
            samples = pool.submit(recognition)
            wait_for(lambda: len(lock._queue) == 2)
            release.set()
            for future in (first, checks, samples):
                future.result(timeout=3)
        self.assertEqual(order, ['recognition', 'wakeup'])

    def test_a_wakeup_check_yields_to_recognition_for_at_most_its_limit(self):
        lock = InferenceLock(wakeup_max_wait=0.05)
        stop, waited = (threading.Event(), [])

        def recognition_sample():
            with lock.live_work():
                while not stop.is_set():
                    with lock('detect'):
                        time.sleep(0.01)

        def wakeup():
            started = time.monotonic()
            with lock.wakeup_work(), lock('detect'):
                waited.append(time.monotonic() - started)
        with ThreadPoolExecutor(2) as pool:
            sample = pool.submit(recognition_sample)
            wait_for(lambda: lock._live_reservations == 1)
            pool.submit(wakeup).result(timeout=2)
            stop.set()
            sample.result(timeout=2)
        self.assertGreaterEqual(waited[0], 0.045)
        self.assertLess(waited[0], 0.5)

    def test_recognition_from_several_cameras_is_served_in_arrival_order(self):
        lock = InferenceLock()
        held, release, order = (threading.Event(), threading.Event(), [])

        def sample(camera):
            with camera_tag(camera), lock('detect'):
                order.append(camera)
        with ThreadPoolExecutor(4) as pool:
            first = pool.submit(self.hold, lock, held, release)
            self.assertTrue(held.wait(1))
            futures = []
            for n, camera in enumerate(('A', 'B', 'C'), start=1):
                futures.append(pool.submit(sample, camera))
                wait_for(lambda n=n: len(lock._queue) == n)
            release.set()
            for future in [first, *futures]:
                future.result(timeout=3)
        self.assertEqual(order, ['A', 'B', 'C'])

    def test_shadow_runs_last_and_is_skipped_when_the_engine_stays_busy(self):
        lock = InferenceLock()
        held, release = (threading.Event(), threading.Event())
        with ThreadPoolExecutor(1) as pool:
            first = pool.submit(self.hold, lock, held, release)
            self.assertTrue(held.wait(1))
            started = time.monotonic()
            with camera_tag('front'), self.assertRaises(TimeoutError):
                with lock.wakeup_work(shadow=True), lock('detect'):
                    pass
            self.assertLess(time.monotonic() - started, 1.0)
            release.set()
            first.result(timeout=3)
        self.assertEqual(lock.report()['cameras']['front']['shadow']['skipped'], 1)
        self.assertEqual(lock._queue, {})
        held, release, order = (threading.Event(), threading.Event(), [])

        def shadow():
            with lock.wakeup_work(shadow=True), lock('detect'):
                order.append('shadow')

        def background():
            with lock.background_work(), lock('detect'):
                order.append('background')
        with patch.object(engine_module, 'SHADOW_MAX_WAIT', 5), ThreadPoolExecutor(3) as pool:
            first = pool.submit(self.hold, lock, held, release)
            self.assertTrue(held.wait(1))
            last = pool.submit(shadow)
            wait_for(lambda: len(lock._queue) == 1)
            middle = pool.submit(background)
            wait_for(lambda: len(lock._queue) == 2)
            release.set()
            for future in (first, last, middle):
                future.result(timeout=3)
        self.assertEqual(order, ['background', 'shadow'])

    def test_statistics_name_what_a_call_waited_behind(self):
        lock = InferenceLock(wakeup_max_wait=5)
        held, release, blocker = (threading.Event(), threading.Event(), [])

        def check():
            with camera_tag('2'), lock.wakeup_work(), lock('detect'):
                held.set()
                release.wait(3)

        def sample():
            with camera_tag('Enterance'), lock('detect'):
                blocker.append(lock.top_blocker())
        with ThreadPoolExecutor(2) as pool:
            first = pool.submit(check)
            self.assertTrue(held.wait(1))
            second = pool.submit(sample)
            wait_for(lambda: len(lock._queue) == 1)
            time.sleep(0.05)
            release.set()
            first.result(timeout=3)
            second.result(timeout=3)
        self.assertEqual(blocker, ['wakeup'])
        cameras = lock.report()['cameras']
        self.assertEqual(cameras['2']['wakeup']['calls'], 1)
        row = cameras['Enterance']['recognition']
        self.assertEqual(row['calls'], 1)
        self.assertGreaterEqual(row['wait_p50_ms'], 40)
        self.assertGreaterEqual(row['blocked_by_ms']['wakeup@2'], 40)
import tests.test_access1 as access1_base
import sqlite3
class Access1DatabaseBusyTests(unittest.TestCase):
    setUp = access1_base.Access1Tests.setUp
    event = access1_base.Access1Tests.event
    ready = access1_base.Access1Tests.ready

    def test_a_held_write_lock_ends_the_request_within_the_evidence_window(self):
        self.ready()
        # 7.6.11: the request is reserved in its own journal; another process holding it is the case.
        holder = sqlite3.connect(self.integration.journal.path, isolation_level=None)
        self.addCleanup(holder.close)
        holder.execute('BEGIN IMMEDIATE')
        started = time.monotonic()
        event = self.event()
        event['evidence_ts'] = time.time() - 9.7      # about 0.3 s of validity left
        result = self.integration.present(event)
        elapsed = time.monotonic() - started
        holder.execute('ROLLBACK')
        self.assertEqual((result['state'], result['reason']), ('blocked', 'database_busy'))
        self.assertLess(elapsed, 2.0)
        self.integration.transport.call.assert_not_called()

    def test_a_free_database_is_unchanged(self):
        self.ready()
        self.assertEqual(self.integration.present(self.event())['state'], 'accepted')


class EngineIntegrationTests(unittest.TestCase):
    def test_native_releases_backups_and_restores_tuned_ort_on_failure(self):
        from tests.test_native_openvino import AutoBackendTests
        engine, factory, _, _ = AutoBackendTests().engine(devices=["CPU"])
        self.assertIsNone(engine._native_originals)
        options = factory.call_args.kwargs["sess_options"]
        sessions = []
        def reload(path, **kwargs):
            self.assertIs(kwargs["sess_options"], options)
            self.assertEqual(kwargs["providers"], ["CPUExecutionProvider"])
            session = SimpleNamespace(get_providers=lambda: kwargs["providers"])
            sessions.append(session)
            return session
        with patch("onnxruntime.InferenceSession", side_effect=reload):
            engine.app.models["detection"].session.on_failure()
        self.assertEqual(len(sessions), 2)
        self.assertEqual(engine.active_backend, "cpu")
        self.assertEqual(engine.backend_generation, 2)
        self.assertEqual(engine.native_precision, None)

    def test_f16_failure_retries_same_gpu_in_f32_and_invalidates_old_callbacks(self):
        from tests.test_native_openvino import AutoBackendTests
        engine, _, _, _ = AutoBackendTests().engine(devices=["GPU.1", "CPU"], gpu_precision="f16")
        engine.native_precision = "f16"
        old = engine.app.models["detection"].session
        replacement = {task: SimpleNamespace(device="GPU.1", precision="f32", on_failure=None)
                       for task in engine.app.models}
        with patch("app.native_openvino.prepare_sessions", return_value=(replacement, 0, 0)) as compile_models:
            old.on_failure()
        self.assertEqual(compile_models.call_args.args[1], "GPU.1")
        self.assertEqual(compile_models.call_args.kwargs["precision"], "f32")
        self.assertEqual(engine.native_precision, "f32")
        self.assertEqual(engine.backend_generation, 2)
        self.assertIsNone(old.on_failure)
        self.assertIsNone(engine._native_originals)

    def test_cpu_liveness_parallel_only_with_confirmed_native_gpu(self):
        engine = FaceEngine.__new__(FaceEngine)
        engine._lock = InferenceLock()
        engine._liveness_lock = threading.Lock()
        engine.native_device = "GPU.0"
        detector = SimpleNamespace(providers=lambda: ["CPUExecutionProvider"])
        with engine.liveness_work(detector):
            self.assertTrue(engine._liveness_lock.locked())
            self.assertFalse(engine._lock._busy)
        engine.native_device = "CPU"
        with engine.liveness_work(detector):
            self.assertTrue(engine._lock._busy)
        engine.native_device = "GPU.0"
        with engine.liveness_work(SimpleNamespace(providers=lambda: None)):
            self.assertTrue(engine._lock._busy)

    def test_default_precision_requests_f16_and_explicit_f32_is_respected(self):
        from tests.test_native_openvino import AutoBackendTests
        engine, _, compiler, _ = AutoBackendTests().engine(devices=["GPU.0"])
        self.assertEqual(compiler.call_args.kwargs["precision"], "f16")
        _, _, explicit, _ = AutoBackendTests().engine(devices=["GPU.0"], gpu_precision="f32")
        self.assertEqual(explicit.call_args.kwargs["precision"], "f32")
        self.assertEqual(engine.cpu_allow_spinning, False)


class ExpiredSchedulerTests(unittest.TestCase):
    def test_expired_background_cannot_enter_even_when_engine_is_free(self):
        lock = InferenceLock()
        with lock.background_work(timeout=0), self.assertRaises(TimeoutError):
            with lock:
                self.fail("expired work was admitted")
        self.assertEqual(lock._queue, {})
        self.assertFalse(lock._busy)

    def test_shadow_deadline_cannot_be_bypassed_after_context_setup(self):
        lock = InferenceLock()
        with patch.object(engine_module, "SHADOW_MAX_WAIT", 0):
            with lock.wakeup_work(shadow=True), self.assertRaises(TimeoutError):
                with lock:
                    self.fail("expired shadow work was admitted")
        self.assertEqual(lock.stats.report()["-"]["shadow"]["skipped"], 1)


class LivenessFallbackConcurrencyTests(unittest.TestCase):
    def test_pad_remains_serialized_across_gpu_to_cpu_fallback(self):
        engine = FaceEngine.__new__(FaceEngine)
        engine._lock = InferenceLock()
        engine._liveness_lock = threading.Lock()
        engine.native_device = "GPU.0"
        detector = SimpleNamespace(providers=lambda: ["CPUExecutionProvider"])
        held, release, second = threading.Event(), threading.Event(), threading.Event()
        def first_pad():
            with engine.liveness_work(detector):
                held.set()
                release.wait(2)
        def second_pad():
            with engine.liveness_work(detector):
                second.set()
        with ThreadPoolExecutor(2) as pool:
            first = pool.submit(first_pad)
            self.assertTrue(held.wait(1))
            engine.native_device = "CPU"
            next_pad = pool.submit(second_pad)
            try:
                self.assertFalse(second.wait(.1), "same PAD session ran concurrently during fallback")
            finally:
                release.set()
            first.result(timeout=2)
            next_pad.result(timeout=2)
        self.assertTrue(second.is_set())


class LazyReloadRecoveryTests(unittest.TestCase):
    def test_failed_ort_reload_remains_retryable_without_replaying_failed_call(self):
        from tests.test_native_openvino import AutoBackendTests
        engine, _, _, _ = AutoBackendTests().engine(devices=["CPU"])
        native_session = engine.app.models["detection"].session
        with patch("onnxruntime.InferenceSession", side_effect=RuntimeError("temporary reload failure")):
            with self.assertRaises(RuntimeError):
                native_session.on_failure()
        self.assertIsNotNone(native_session.on_failure)
        self.assertEqual(engine.fallback_reason, "onnx_runtime_reload_failed")
        with patch("onnxruntime.InferenceSession", side_effect=lambda *a, **kw: SimpleNamespace(get_providers=lambda: kw["providers"])):
            native_session.on_failure()
        self.assertEqual(engine.active_backend, "cpu")
        self.assertIsNone(native_session.on_failure)
        self.assertGreaterEqual(engine.backend_generation, 4)
