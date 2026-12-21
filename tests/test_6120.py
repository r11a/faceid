"""6.12.0: GPU f16, ONNX Runtime copies loaded only on failure, `auto` picks OpenVINO."""
import gc
import sys
import tempfile
import unittest
import weakref
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np

from app.engine import FaceEngine
from app.hardware import auto_cpu_threads
from app.native_openvino import NativeSession, gpu_precision, prepare_sessions
from app.recognition_capture import _engine_snapshot
from app.setup_wizard import effective_config

N100_GPU = ("FP32", "BIN", "FP16", "INT8", "GPU_USM_MEMORY", "EXPORT_IMPORT")  # benchmark 2026-12-10
NVIDIA_OPENCL = ("FP32", "BIN", "INT8", "EXPORT_IMPORT")  # the PC: OpenVINO GPU without FP16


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
        self.assertEqual(self.prepare("GPU", FakeCore()), [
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


class FakeNative:
    def __init__(self, device, precision):
        self.device = "GPU.0" if device == "GPU" else "CPU"
        self.precision = precision if device == "GPU" else "f32"
        self.inputs = [SimpleNamespace(name="x")]
        self.on_failure = None

    def get_providers(self):
        return ["OpenVINONative"]


class EngineTests(unittest.TestCase):
    """FaceEngine with InsightFace, ONNX Runtime and OpenVINO replaced by fakes."""

    def setUp(self):
        self.working = {"GPU", "CPU"}
        self.capabilities = N100_GPU
        self.calls = []
        self.reloads = []

    def prepare(self, models, device, det_size, cache_dir, cpu_threads=0, precision="f16"):
        self.calls.append((device, cpu_threads, precision))
        if device not in self.working:
            raise RuntimeError(f"{device} unavailable")
        chosen = gpu_precision(FakeCore(self.capabilities), precision) if device == "GPU" else "f32"
        return {task: FakeNative(device, chosen) for task in ("detection", "recognition")}, 1.0, 1.0

    def onnxruntime(self, providers):
        class SessionOptions:
            def __init__(self):
                self.intra_op_num_threads = 0
                self.entries = {}

            def add_session_config_entry(self, key, value):
                self.entries[key] = value

        def reload(path, providers, **kwargs):
            self.reloads.append((path, providers, kwargs))
            return OnnxSession(path)

        return SimpleNamespace(get_available_providers=lambda: list(providers),
                               SessionOptions=SessionOptions, InferenceSession=reload)

    def engine(self, *, openvino=True, ort_providers=("CPUExecutionProvider",), **kwargs):
        detection = SimpleNamespace(model_file="det_10g.onnx", session=OnnxSession("det_10g.onnx"),
                                    static_shape_sessions=True)
        recognition = SimpleNamespace(model_file="w600k_r50.onnx", session=OnnxSession("w600k_r50.onnx"),
                                      input_size=(112, 112))
        self.originals = [weakref.ref(detection.session), weakref.ref(recognition.session)]
        analysis = SimpleNamespace(prepare=lambda **kw: None, get=lambda image: [], det_model=detection,
                                   models={"detection": detection, "recognition": recognition})
        self.factory = Mock(return_value=analysis)
        self.ort = self.onnxruntime(ort_providers)
        with patch.dict(sys.modules, {"insightface.app": SimpleNamespace(FaceAnalysis=self.factory),
                                      "onnxruntime": self.ort}), \
                patch("app.native_openvino.available", return_value=openvino), \
                patch("app.native_openvino.discover_devices", return_value=(["CPU", "GPU"], None)), \
                patch("app.hardware.cpu_budget", return_value=4), \
                patch("app.native_openvino.prepare_sessions", side_effect=self.prepare):
            # 7.1.1: an N100 as OpenVINO and the CPU budget see it (one GPU, 4 CPUs).
            return FaceEngine(**kwargs)

    def fail(self, engine):
        with patch.dict(sys.modules, {"onnxruntime": self.ort}), \
                patch("app.native_openvino.prepare_sessions", side_effect=self.prepare):
            engine._native_failed()

    def test_auto_prefers_the_gpu_in_f16(self):
        engine = self.engine()
        self.assertEqual(self.calls, [("GPU", auto_cpu_threads(4), "f16")])
        self.assertEqual((engine.active_backend, engine.native_device, engine.native_precision),
                         ("openvino_gpu", "GPU.0", "f16"))
        self.assertEqual(engine.health()["native_precision"], "f16")
        self.assertFalse(engine.app.models["detection"].static_shape_sessions)

    def test_auto_falls_back_to_openvino_cpu_with_two_threads(self):
        self.working = {"CPU"}
        engine = self.engine()
        self.assertEqual(self.calls, [("GPU", 2, "f16"), ("CPU", 2, "f16")])
        self.assertEqual((engine.active_backend, engine.native_precision), ("openvino_cpu", "f32"))
        self.calls.clear()
        self.engine(cpu_threads=3)
        self.assertEqual(self.calls[-1], ("CPU", 3, "f16"))  # an explicit value is respected

    def test_explicit_backends_are_unchanged(self):
        self.engine(backend="openvino_cpu")
        self.assertEqual(self.calls, [("CPU", 0, "f16")])  # 0 = all threads, as in 6.11.0
        self.calls.clear()
        self.assertEqual(self.engine(backend="openvino_gpu").native_precision, "f16")
        self.assertEqual(self.calls, [("GPU", 0, "f16")])
        self.calls.clear()
        self.assertEqual(self.engine(backend="cpu").providers, ["CPUExecutionProvider"])
        self.assertEqual(self.calls, [])

    def test_gpu_precision_setting(self):
        self.assertEqual(self.engine(backend="openvino_gpu", gpu_precision="f32").native_precision, "f32")
        self.assertEqual(self.calls, [("GPU", 0, "f32")])
        self.capabilities = NVIDIA_OPENCL
        self.assertEqual(self.engine(backend="openvino_gpu").native_precision, "f32")
        with self.assertRaises(ValueError):
            self.engine(gpu_precision="f8")

    def test_onnx_copies_released_after_openvino_starts(self):
        engine = self.engine(backend="openvino_gpu")
        gc.collect()
        self.assertIsNone(engine._native_originals)
        self.assertEqual([ref() for ref in self.originals], [None, None])
        self.assertEqual(engine.health()["models"]["recognition"]["providers"], ["OpenVINONative"])

    def test_failure_reloads_onnx_runtime_with_the_same_options(self):
        engine = self.engine(backend="openvino_cpu", cpu_threads=2, cpu_allow_spinning=False)
        options = self.factory.call_args.kwargs["sess_options"]
        self.working = set()
        self.fail(engine)
        self.assertEqual(self.reloads, [("det_10g.onnx", ["CPUExecutionProvider"], {"sess_options": options}),
                                        ("w600k_r50.onnx", ["CPUExecutionProvider"], {"sess_options": options})])
        self.assertEqual([engine.app.models[task].session.path for task in ("detection", "recognition")],
                         ["det_10g.onnx", "w600k_r50.onnx"])
        self.assertTrue(engine.app.models["detection"].static_shape_sessions)
        self.assertEqual((engine.active_backend, engine.native_precision, engine.backend_generation), ("cpu", None, 2))
        self.assertEqual(engine.health()["models"]["recognition"]["providers"], ["CPUExecutionProvider"])

    def test_f16_failure_retries_the_gpu_in_f32_first(self):
        engine = self.engine()
        self.calls.clear()
        self.fail(engine)
        self.assertEqual(self.calls, [("GPU", 2, "f32")])
        self.assertEqual((engine.native_device, engine.native_precision, self.reloads), ("GPU.0", "f32", []))
        self.assertIsNone(engine._native_originals)
        self.calls.clear()
        self.working = {"CPU"}
        self.fail(engine)  # f32 on the GPU fails too: the CPU, as in 6.11.0
        self.assertEqual(self.calls, [("CPU", 2, "f16")])
        self.assertEqual((engine.active_backend, engine.native_precision, self.reloads), ("openvino_cpu", "f32", []))


class VisibilityTests(unittest.TestCase):

    def test_capture_keeps_only_a_known_precision(self):
        def snapshot(precision):
            return _engine_snapshot(SimpleNamespace(health=lambda: {
                "active_backend": "openvino_gpu", "native_device": "GPU.0", "native_precision": precision}))
        self.assertEqual(snapshot("f16")["native_precision"], "f16")
        self.assertNotIn("native_precision", snapshot("fp99"))


if __name__ == "__main__":
    unittest.main()
