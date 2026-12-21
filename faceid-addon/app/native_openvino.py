"""Run only InsightFace's existing ONNX detector and embedder with native OpenVINO."""
from copy import copy
from functools import partial
from importlib.util import find_spec
import logging
from pathlib import Path
from types import SimpleNamespace
import time

import numpy as np

PROVIDER = "OpenVINONative"
NATIVE_BACKENDS = {
    "openvino_gpu": ("GPU", "CPU"),
    "openvino_cpu": ("CPU",),
}
GPU_PRECISIONS = ("f16", "f32")
WARMUP_RUNS = 3  # GPU kernels finish tuning over the first few inferences.
AROUND_SIZE = 320  # 7.6.7: detector input for the square around a followed face


def available():
    """OpenVINO is installed (the amd64 image only)."""
    return find_spec("openvino") is not None


def discover_devices():
    """7.1.1: OpenVINO's devices (for example GPU.0, GPU.1, CPU) without loading models.
    Returns (devices, error); an error leaves the caller on its usual device order."""
    try:
        import openvino as ov
    except (ImportError, OSError):
        return [], "openvino_unavailable"
    try:
        return [str(device) for device in ov.Core().available_devices], None
    except Exception as error:
        import logging
        logging.getLogger("faceid.engine").warning("OpenVINO discovery failed (%s)", type(error).__name__)
        return [], "openvino_discovery_failed"


def gpu_precision(core, setting="f16", device="GPU"):
    """6.12.0: f16 only where the GPU lists FP16 maths.

    OpenVINO accepts an f16 hint on a GPU without FP16 and reports it back as
    f16 while it computes in f32, so the capability list decides, not the hint.
    """
    if setting != "f16":
        return "f32"
    try:
        capabilities = core.get_property(device, "OPTIMIZATION_CAPABILITIES")
    except Exception:
        return "f32"
    return "f16" if "FP16" in capabilities else "f32"


class NativeSession:
    """Keep InsightFace's ONNX input metadata and named output order.

    With a static ``shape`` the model is compiled for exactly that input (batch
    1, as benchmarked); larger batches run row by row with identical results.
    Only the input/output names are kept, not the ONNX Runtime session, so the
    engine can release that copy while OpenVINO runs (6.12.0).
    """

    def __init__(self, core, model, device, shape, config=None):
        source = model.session
        self.inputs = [SimpleNamespace(name=item.name) for item in source.get_inputs()]
        self.outputs = [SimpleNamespace(name=item.name) for item in source.get_outputs()]
        self.on_failure = None
        if len(self.inputs) != 1:
            raise ValueError("Expected one model input")
        graph = core.read_model(str(model.model_file))
        if shape is not None:
            graph.reshape({self.inputs[0].name: list(shape)})
        config = {"PERFORMANCE_HINT": "LATENCY", "INFERENCE_PRECISION_HINT": "f32", **(config or {})}
        self.precision = str(config["INFERENCE_PRECISION_HINT"])
        self.compiled = core.compile_model(graph, device, config)
        devices = list(self.compiled.get_property("EXECUTION_DEVICES"))
        # 7.1.1: an indexed request (GPU.1) must run exactly there; a plain one (GPU) on its kind.
        if len(devices) != 1 or (devices[0] != device and devices[0].split(".")[0] != device):
            raise RuntimeError("Unexpected OpenVINO execution device")
        self.device = devices[0]
        self.input = self.compiled.input(self.inputs[0].name)
        self.output_ports = {item.name: self.compiled.output(item.name) for item in self.outputs}
        if shape is not None:
            self.fixed_single = shape[0] == 1
        else:
            batch = self.input.partial_shape[0]
            self.fixed_single = batch.is_static and batch.get_length() == 1

        # One request per static model. Only an engine that validated the
        # independent requests at startup may opt into asynchronous dispatch.
        self.static_shape = tuple(shape) if shape is not None else None
        self.async_mode = False
        self.request = None
        if shape is not None and len(self.outputs) == 9 and hasattr(self.compiled, "create_infer_request"):
            self.request = self.compiled.create_infer_request()

    def get_inputs(self):
        return self.inputs

    def get_outputs(self):
        return self.outputs

    def get_providers(self):
        return [PROVIDER]

    def run(self, output_names, input_feed):
        names = [item.name for item in self.outputs] if output_names is None else output_names
        ports = [self.output_ports[name] for name in names]
        sample = input_feed[self.inputs[0].name]

        def infer(batch):
            inputs = {self.input: batch}
            if self.async_mode:
                # The caller owns this model's slot until the output copy.
                # A different camera can run the other model while we wait.
                self.request.start_async(inputs, share_inputs=True)
                self.request.wait()
                result = self.request.results
            elif self.request is not None:
                try:
                    result = self.request.infer(inputs, share_inputs=True, share_outputs=True)
                except (TypeError, NotImplementedError):
                    self.request = None
            if self.request is None:
                result = self.compiled(inputs)
            values = [np.asarray(result[port]).copy() for port in ports]
            # 6.12.0: a NaN or inf output is a failed inference (this also guards f16 overflow).
            if not all(np.isfinite(value).all() for value in values):
                raise FloatingPointError("OpenVINO returned a non-finite output")
            return values

        try:
            if self.fixed_single and len(sample) > 1:
                rows = [infer(sample[index:index + 1]) for index in range(len(sample))]
                return [np.concatenate(parts, axis=0) for parts in zip(*rows, strict=True)]
            return infer(sample)
        except Exception:
            if self.on_failure is not None:
                self.on_failure()
            raise


def prepare_overlap(models, around_detector=None):
    """Validate bounded detector + embedding pairs before enabling overlap.

    Probe dedicated requests only. If the runtime lacks support, keep every
    warmed synchronous session intact, without attempting any identity calls.
    """
    try:
        sessions = [models[name].session for name in ("detection", "recognition")]
        if around_detector is not None:
            sessions.append(around_detector.session)
        if any(type(s) is not NativeSession or not s.static_shape or not s.fixed_single
               or not s.device.startswith("GPU") or s.device != sessions[0].device
               or s.precision != "f16" for s in sessions):
            return False
        requests = [s.compiled.create_infer_request() for s in sessions]
        if len(set(map(id, requests))) != len(sessions):
            return False
        inputs = [{s.input: np.zeros(s.static_shape, dtype=np.float32)} for s in sessions]
        reference = [req.infer(feed, share_outputs=False) for req, feed in zip(requests, inputs)]
        for detector in (0, 2) if around_detector is not None else (0,):
            # Always join both requests, including partial submission errors.
            first, second = requests[detector], requests[1]
            first.start_async(inputs[detector], share_inputs=True)
            try:
                second.start_async(inputs[1], share_inputs=True)
                second.wait()
            finally:
                first.wait()
            for idx in (detector, 1):
                result = requests[idx].results
                for port in sessions[idx].output_ports.values():
                    if not np.isfinite(result[port]).all() or not np.array_equal(result[port], reference[idx][port]):
                        raise ValueError("OpenVINO asynchronous output mismatch")
        for s, req in zip(sessions, requests):
            s.request = req
            s.async_mode = True
        return True
    except Exception as error:
        logging.getLogger("faceid.engine").warning(
            "OpenVINO request pair unavailable (%s), keeping serial inference", type(error).__name__)
        return False


def live_detector(detector):
    """Keep SCRFD preprocessing, sorting and NMS. Only specialize the known 3-head layout."""
    if (type(detector).__name__ != "SCRFD" or type(detector).__module__ != "insightface.model_zoo.scrfd"
            or detector.fmc != 3 or not detector.use_kps or detector._num_anchors != 2
            or tuple(detector._feat_stride_fpn) != (8, 16, 32) or len(detector.output_names) != 9
            or not hasattr(detector, "_prepare_input_blob")):
        return detector
    # A per-call view avoids changing the shared model or the fallback path.
    view = copy(detector)
    view.forward = partial(_sparse_forward, detector)
    return view


def _sparse_forward(detector, image, threshold):
    """Decode only passing anchors, in the same row-major order as SCRFD."""
    from insightface.model_zoo.scrfd import distance2bbox, distance2kps

    size = tuple(image.shape[1::-1])
    blob = detector._prepare_input_blob(image, size)
    session = detector._session_for_input_size(size)
    heads = session.run(detector.output_names, {detector.input_name: blob})
    if detector.batched:
        heads = [head[0] for head in heads]
    scores, boxes, landmarks = [], [], []
    for i, stride in enumerate(detector._feat_stride_fpn):
        width = size[0] // stride
        count = width * (size[1] // stride) * 2
        confidence, offsets, points = heads[i], heads[i+3], heads[i+6]
        if (confidence.shape != (count, 1) or offsets.shape != (count, 4) or points.shape != (count, 10)):
            raise ValueError("Unexpected SCRFD detector output layout")
        keep = np.flatnonzero(confidence[:, 0] >= threshold)
        scores.append(confidence[keep])
        # Each grid cell has two adjacent anchors. Never prune by rank or
        # geometry. Use the vendor coordinate functions on exactly these rows.
        cells = keep // 2
        centers = np.column_stack((cells % width, cells // width)).astype(np.float32) * stride
        boxes.append(distance2bbox(centers, offsets[keep] * stride))
        landmarks.append(distance2kps(centers, points[keep] * stride).reshape(len(keep), 5, 2))
    return scores, boxes, landmarks


def input_shapes(models, detector_size):
    width, height = models["recognition"].input_size
    return {"detection": (1, 3, detector_size, detector_size), "recognition": (1, 3, height, width)}


def _core(device, cache_dir, cpu_threads, precision):
    """OpenVINO and the options every model gets on this device."""
    import openvino as ov

    core = ov.Core()
    config = {}
    if device.split(".")[0] == "GPU":
        Path(cache_dir).mkdir(parents=True, exist_ok=True)
        core.set_property({"CACHE_DIR": str(cache_dir)})
        config["INFERENCE_PRECISION_HINT"] = gpu_precision(core, precision, device)
        # 7.6.6: sleep while the GPU works. The default spins one CPU core for the whole inference.
        config["GPU_QUEUE_THROTTLE"] = "LOW"
    elif cpu_threads:
        # OpenVINO CPU would otherwise take every core from Frigate and the reader.
        config["INFERENCE_NUM_THREADS"] = int(cpu_threads)
    return core, config


def _warm_up(session, shape):
    values = session.run(None, {session.inputs[0].name: np.zeros(shape, np.float32)})
    if not values or any(value.size == 0 or not np.isfinite(value).all() for value in values):
        raise RuntimeError("Invalid OpenVINO warmup output")


def prepare_sessions(models, device, detector_size, cache_dir, cpu_threads=0, precision="f16"):
    input_sizes = getattr(models["detection"], "input_sizes", None)
    if input_sizes and any(tuple(size) != (detector_size, detector_size) for size in input_sizes):
        raise ValueError("Expected the configured single detector resolution")
    core, config = _core(device, cache_dir, cpu_threads, precision)
    shapes = input_shapes(models, detector_size)
    started = time.perf_counter()
    sessions = {task: NativeSession(core, models[task], device, shapes[task], config) for task in shapes}
    setup_ms = round((time.perf_counter() - started) * 1000, 2)
    started = time.perf_counter()
    for _ in range(WARMUP_RUNS):
        for task, session in sessions.items():
            _warm_up(session, shapes[task])
    return sessions, setup_ms, round((time.perf_counter() - started) * 1000, 2)


def prepare_around(detector, device, cache_dir, cpu_threads=0, precision="f16"):
    """7.6.7: the same detector model, compiled for the square around a followed face."""
    core, config = _core(device, cache_dir, cpu_threads, precision)
    shape = (1, 3, AROUND_SIZE, AROUND_SIZE)
    session = NativeSession(core, detector, device, shape, config)
    for _ in range(WARMUP_RUNS):
        _warm_up(session, shape)
    view = copy(detector)   # SCRFD's own resize, decoding and NMS on this session
    view.session, view.static_shape_sessions = session, False
    view.input_sizes = [(AROUND_SIZE, AROUND_SIZE)]
    return view
