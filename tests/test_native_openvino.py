import sys
import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np

from app.engine import FaceEngine
from app.native_openvino import NativeSession, prepare_sessions
from app.stream_observation import StreamObservations


class NativeOpenVINOTests(unittest.TestCase):
    def test_named_outputs_keep_onnx_order_and_support_batch(self):
        model = SimpleNamespace(model_file="fixture.onnx", session=SimpleNamespace(
            get_inputs=lambda: [SimpleNamespace(name="image")],
            get_outputs=lambda: [SimpleNamespace(name=name) for name in ("scores", "boxes")]))
        dim = SimpleNamespace(is_static=True, get_length=lambda: 1)

        class Compiled:
            def get_property(self, name):
                return ["GPU.0"]

            def input(self, name):
                return port

            def output(self, name):
                return name

            def __call__(self, inputs):
                value = list(inputs.values())[0]
                return {"boxes": value + 2, "scores": value + 1}

        class Input:
            partial_shape = [dim]

        port = Input()
        core = SimpleNamespace(read_model=lambda path: object(), compile_model=lambda *args: Compiled())
        adapter = NativeSession(core, model, "GPU", None)
        self.assertEqual(NativeSession(core, model, "GPU.0", None).device, "GPU.0")
        with self.assertRaisesRegex(RuntimeError, "Unexpected OpenVINO execution device"):
            NativeSession(core, model, "GPU.1", None)
        batch = np.array([[0], [10]], np.float32)
        scores, boxes = adapter.run(None, {"image": batch})
        np.testing.assert_array_equal(scores, [[1], [11]])
        np.testing.assert_array_equal(boxes, [[2], [12]])
        np.testing.assert_array_equal(adapter.run(["boxes"], {"image": batch})[0], boxes)

    def test_static_detector_reuses_request_without_aliasing_or_masking_errors(self):
        names = [str(i) for i in range(9)]
        model = SimpleNamespace(model_file="fixture.onnx", session=SimpleNamespace(
            get_inputs=lambda: [SimpleNamespace(name="image")],
            get_outputs=lambda: [SimpleNamespace(name=name) for name in names]))
        compiled = Mock()
        compiled.get_property.return_value = ["GPU.0"]
        compiled.input.return_value = "image"
        compiled.output.side_effect = str
        core = Mock()
        core.compile_model.return_value = compiled
        buf = np.ones(1, np.float32)
        request = compiled.create_infer_request.return_value
        request.infer.return_value = {k: buf for k in names}
        native = NativeSession(core, model, "GPU", (1, 3, 640, 640))
        batch = {"image": np.zeros((1, 3, 640, 640), np.float32)}
        values = native.run(None, batch)
        request.infer.assert_called_once_with(batch, share_inputs=True, share_outputs=True)
        buf[:] = 2
        self.assertEqual(native.run(None, batch)[0][0], 2)
        self.assertEqual(values[0][0], 1)
        compiled.create_infer_request.assert_called_once()
        native.on_failure = Mock()
        buf[:] = np.nan
        with self.assertRaises(FloatingPointError):
            native.run(None, batch)
        native.on_failure.assert_called_once()
        request.infer.side_effect = TypeError
        compiled.return_value = {k: np.ones(1) for k in names}
        self.assertEqual(native.run(None, batch)[0][0], 1)
        self.assertIsNone(native.request)

    def test_rejects_nonfinite_detector_or_recognition_warmup(self):
        models = {"detection": SimpleNamespace(), "recognition": SimpleNamespace(input_size=(112, 112))}
        for invalid in models:
            with self.subTest(invalid=invalid):
                def session(_core, model, _device, _shape, config):
                    self.assertEqual(config["INFERENCE_NUM_THREADS"], 2)
                    value = np.nan if model is models[invalid] else 1.
                    return SimpleNamespace(inputs=[SimpleNamespace(name="image")],
                                           run=lambda *args: [np.array([value])])
                with patch.dict(sys.modules, {"openvino": SimpleNamespace(Core=Mock)}), \
                     patch("app.native_openvino.NativeSession", side_effect=session), \
                     self.assertRaisesRegex(RuntimeError, "Invalid OpenVINO warmup"):
                    prepare_sessions(models, "CPU", 640, None, cpu_threads=2)

    def test_mid_event_failure_restores_sessions_and_invalidates_active_event(self):
        engine = FaceEngine.__new__(FaceEngine)
        engine.backend_generation = 0
        engine.native_device = "GPU.0"
        engine._native_cpu_devices = ("CPU",)
        engine._native_originals = {"detection": Mock(), "recognition": Mock()}
        engine.app = SimpleNamespace(models={task: SimpleNamespace(session=Mock())
                                            for task in engine._native_originals})
        engine._native_detector_static_shapes = True
        engine.app.models["detection"].static_shape_sessions = False
        engine.models = {task: {} for task in engine._native_originals}
        processor = SimpleNamespace(engine=engine)
        streams = StreamObservations(processor)
        session = {"eid": "old", "backend_generation": 0}
        streams.sessions["old"] = session
        with patch.object(engine, "_select_native") as select:
            engine._native_failed()
        select.assert_called_once_with(("CPU",))
        for task, original in engine._native_originals.items():
            self.assertIs(engine.app.models[task].session, original)
        self.assertTrue(engine.app.models["detection"].static_shape_sessions)
        self.assertEqual(streams.valid(session), "inference_backend_changed")


class AutoBackendTests(unittest.TestCase):
    def engine(self, *, devices=(), available=("CPUExecutionProvider",), fails=(),
               session_providers=None, load_errors=(), **options):
        def load(**kwargs):
            primary = kwargs["providers"][0]
            if primary in load_errors:
                raise RuntimeError(f"cannot initialize {primary}")
            models = {task: SimpleNamespace(model_file=task + ".onnx",
                        session=SimpleNamespace(get_providers=lambda: session_providers or kwargs["providers"]))
                      for task in ("detection", "recognition")}
            return SimpleNamespace(models=models, prepare=Mock())
        def prepare(models, device, *args, **kw):
            if device in fails:
                raise RuntimeError("local plugin failure")
            precision = kw.get("precision", "f16") if device.startswith("GPU") else "f32"
            return {name: SimpleNamespace(device=device, precision=precision, on_failure=None) for name in models}, 1, 2
        factory = Mock(side_effect=load)
        ort = SimpleNamespace(get_available_providers=lambda: list(available), SessionOptions=Mock)
        ov = Mock()
        ov.Core.return_value.available_devices = list(devices)
        with ExitStack() as stack:
            stack.enter_context(patch.dict(sys.modules, {"onnxruntime": ort, "openvino": ov,
                                      "insightface.app": SimpleNamespace(FaceAnalysis=factory)}))
            compiler = stack.enter_context(patch("app.native_openvino.prepare_sessions", side_effect=prepare))
            engine = FaceEngine(**options)
        return engine, factory, compiler, ov

    def test_auto_prefers_gpu_even_when_cpu_reported_first(self):
        engine, factory, compiler, _ = self.engine(devices=["CPU", "GPU.1"])
        facts = engine.health()["hardware"]
        self.assertEqual(facts["requested_backend"], "auto")
        self.assertEqual(facts["active_backend"], "openvino_gpu")
        self.assertEqual(facts["openvino_devices"], ["CPU", "GPU.1"])
        self.assertIsNone(facts["fallback_reason"])
        self.assertTrue(factory.call_args.kwargs["sess_options"].intra_op_num_threads > 0)
        self.assertEqual([c.args[1] for c in compiler.call_args_list], ["GPU.1"])

    def test_gpu_falls_back_through_cpu_and_reports_the_failure(self):
        engine, _, compiler, _ = self.engine(devices=["CPU", "GPU.0"], fails={"GPU.0"})
        self.assertEqual([c.args[1] for c in compiler.call_args_list], ["GPU.0", "CPU"])
        self.assertEqual(engine.active_backend, "openvino_cpu")
        self.assertEqual(engine.health()["hardware"]["fallback_reason"], "openvino_gpu_setup_failed")
        with patch("onnxruntime.InferenceSession", side_effect=lambda *a, **kw: SimpleNamespace(get_providers=lambda: kw["providers"])):
            engine.app.models["detection"].session.on_failure()
        self.assertEqual(engine.active_backend, "cpu")
        self.assertEqual(engine.health()["hardware"]["fallback_reason"], "openvino_cpu_runtime_failed")
        self.assertGreater(engine.backend_generation, 0)
        for name, original in engine._native_originals.items():
            self.assertIs(engine.app.models[name].session, original)

    def test_advertised_cuda_with_cpu_only_sessions_uses_tuned_fallback(self):
        engine, factory, _, _ = self.engine(available=["CUDAExecutionProvider", "CPUExecutionProvider"],
                                              session_providers=["CPUExecutionProvider"], devices=["GPU.0"])
        first, fallback = factory.call_args_list
        self.assertEqual(first.kwargs["providers"][0], "CUDAExecutionProvider")
        self.assertNotIn("sess_options", first.kwargs)
        self.assertEqual(fallback.kwargs["providers"], ["CPUExecutionProvider"])
        self.assertGreater(fallback.kwargs["sess_options"].intra_op_num_threads, 0)
        self.assertEqual(engine.active_backend, "openvino_gpu")
        self.assertEqual(engine.health()["hardware"]["fallback_reason"], "ort_accelerator_unavailable")

    def test_auto_handles_accelerator_startup_failure_but_explicit_errors_propagate(self):
        available = ["CUDAExecutionProvider", "CPUExecutionProvider"]
        engine, factory, _, _ = self.engine(available=available, load_errors={"CUDAExecutionProvider"}, devices=["GPU.0"])
        self.assertEqual(factory.call_count, 2)
        self.assertEqual(engine.active_backend, "openvino_gpu")
        self.assertEqual(engine.health()["hardware"]["fallback_reason"], "ort_accelerator_setup_failed")
        with self.assertRaisesRegex(RuntimeError, "cannot initialize CUDA"):
            self.engine(backend="cuda", available=available, load_errors=available)
        with self.assertRaisesRegex(RuntimeError, "cannot initialize CPU"):
            self.engine(available=available, load_errors=available)

    def test_all_compile_failures_leave_original_ort_models(self):
        engine, _, compiler, _ = self.engine(devices=["CPU", "GPU.0"], fails={"CPU", "GPU.0"})
        self.assertEqual([c.args[1] for c in compiler.call_args_list], ["GPU.0", "CPU"])
        self.assertEqual(engine.health()["hardware"]["fallback_reason"], "openvino_cpu_setup_failed")
        self.assertEqual(engine.active_backend, "cpu")
        for name, original in engine._native_originals.items():
            self.assertIs(engine.app.models[name].session, original)

    def test_runtime_gpu_falls_back_to_detected_cpu_and_invalidates_previous_callbacks(self):
        engine, _, _, _ = self.engine(devices=["GPU.1", "CPU"], gpu_precision="f32")
        old = engine.app.models["recognition"].session
        cpu_models = {name: SimpleNamespace(device="CPU", on_failure=None) for name in engine.app.models}
        with patch("app.native_openvino.prepare_sessions", return_value=(cpu_models, 0, 0)) as compiler:
            old.on_failure()
        self.assertEqual(compiler.call_args.args[1], "CPU")
        self.assertEqual(engine.active_backend, "openvino_cpu")
        self.assertEqual(engine.health()["hardware"]["fallback_reason"], "openvino_gpu_runtime_failed")
        self.assertIsNone(old.on_failure)

    def test_explicit_settings_and_accelerated_ort_skip_discovery(self):
        for options, provider in (({"backend": "cpu"}, "cpu"),
                                  ({"providers": ["CPUExecutionProvider"]}, "cpu"),
                                  ({"available": ("CUDAExecutionProvider", "CPUExecutionProvider")}, "cuda")):
            engine, factory, compiler, ov = self.engine(devices=["GPU"], **options)
            compiler.assert_not_called()
            ov.Core.assert_not_called()
            self.assertEqual(engine.active_backend, provider)
            self.assertNotIn("sess_options", factory.call_args.kwargs)
        engine, factory, _, _ = self.engine(cpu_threads=0, cpu_allow_spinning=True)
        self.assertEqual(engine.cpu_threads, 0)
        self.assertNotIn("sess_options", factory.call_args.kwargs)


if __name__ == "__main__":
    unittest.main()
