"""Metrika probe for a private test engine with unchanged ArcFace identities."""

import hashlib
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np
import openvino as ov
from app.native_openvino import AROUND_SIZE, live_detector
from insightface.app.common import Face
from insightface.model_zoo.scrfd import SCRFD

ALT = Path(__file__).resolve().parent
EXPECTED = {
    "met-medium.onnx": "e889c2c549dd275d81243a82b505db3ed4240ec3f2f3b1eb46eb847dcf3c3bdd",
    "point.xml": "1d7e43d3060e8f0328932ae9eeced07ff216eac80f10fd07b58c52fbaf69af58",
    "point.bin": "a7285eec8cb20a50c0ed567c426db6c7b8753c51b47f798f8ef5d8e0fa12d3c5",
}


def filehash(p):
    with open(p, "rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


class Runner:
    def __init__(self, core, path, size, device="GPU"):
        self.on_failure = None
        g = core.read_model(path)
        g.reshape([1, 3, size, size])
        self.inputs = [
            SimpleNamespace(name=g.input().any_name, shape=[1, 3, size, size], type="tensor(float)")
        ]
        self.outputs = [SimpleNamespace(name=o.any_name, shape=list(o.get_shape())) for o in g.outputs]
        config = {"INFERENCE_PRECISION_HINT": "f16", "PERFORMANCE_HINT": "LATENCY", "NUM_STREAMS": "1"}
        if device == "CPU":
            config.update(INFERENCE_PRECISION_HINT="f32", INFERENCE_NUM_THREADS=2)
        self.net = core.compile_model(g, device, config)
        self.req = self.net.create_infer_request()
        self.ports = [self.net.output(o.name) for o in self.outputs]
        self(np.zeros((1, 3, size, size), np.float32))

    def get_inputs(self):
        return self.inputs

    def get_outputs(self):
        return self.outputs

    def __call__(self, x):
        try:
            return self._infer(x)
        except Exception:
            if self.on_failure is not None:
                self.on_failure()
            raise

    def _infer(self, x):
        out = self.req.infer(
            [np.ascontiguousarray(x, dtype=np.float32)], share_inputs=True, share_outputs=True
        )
        values = [out[p].copy() for p in self.ports]
        if not all(np.isfinite(y).all() for y in values):
            raise ValueError("non-finite")
        return values

    def run(self, names, inputs):
        assert names == [o.name for o in self.outputs]
        return self(inputs[self.inputs[0].name])


class Met:
    def detect(self, im):
        boxes, _ = self.d.detect(im, max_num=0, metric="default")
        faces = []
        for b in boxes:
            x1, y1, x2, y2 = map(int, b[:4])
            x1 = max(0, x1)
            y1 = max(0, y1)
            x2 = min(im.shape[1], x2)
            y2 = min(im.shape[0], y2)
            if x2 <= x1 or y2 <= y1:
                continue
            crop = im[y1:y2, x1:x2]
            pts = self.point(cv2.dnn.blobFromImage(crop, 1, (48, 48)))[0].reshape(5, 2)
            pts = pts * np.float32([x2 - x1, y2 - y1]) + np.float32([x1, y1])
            faces.append(SimpleNamespace(bbox=b[:4], det_score=b[4], kps=pts))
        return faces

    def __init__(self, core, size, point, *, model_dir=None, device="GPU"):
        self.point = point
        path = (model_dir or ALT) / "met-medium.onnx"
        d = SCRFD(model_file=str(path), session=Runner(core, path, size, device))
        d.prepare(0, input_size=(size, size), det_thresh=0.5)
        if hasattr(d, "static_shape_sessions"):
            d.static_shape_sessions = False
        d.input_sizes = [(size, size)]
        d.input_size = (size, size)
        self.d = live_detector(d)

    def faces(self, im):
        return [Face(bbox=f.bbox, det_score=f.det_score, kps=f.kps) for f in self.detect(im)]


def check_concurrency(embedding, runners, *, rounds=3):
    """Check the actual candidate request types against serial FP16 outputs before use."""
    if not embedding.async_mode or embedding.precision != "f16":
        raise RuntimeError("Expected a prepared FP16 embedding request")
    rng = np.random.default_rng(780)
    count = 0
    for runner in runners:
        for _ in range(rounds):
            image = rng.uniform(-1, 1, runner.inputs[0].shape).astype(np.float32)
            if image.shape[-1] == 48:
                image = (image + 1) * 127.5
            inp = rng.uniform(-1, 1, embedding.static_shape).astype(np.float32)
            reference = embedding.run(None, {embedding.inputs[0].name: inp})
            heads = runner(image)
            request = embedding.request
            request.start_async({embedding.input: inp}, share_inputs=True)
            try:
                concurrent = runner(image)
            finally:
                request.wait()
            actual = [request.results[embedding.output_ports[o.name]] for o in embedding.outputs]
            for before, after in zip(reference + heads, actual + concurrent, strict=True):
                if not np.isfinite(before).all() or not np.array_equal(before, after):
                    raise ValueError("Candidate output changed during concurrent inference")
            count += 1
    return count


def load_detectors(core, model_dir, device="GPU"):
    for name, digest in EXPECTED.items():
        path = model_dir / name
        if path.is_symlink() or filehash(path) != digest:
            raise ValueError("Unexpected model: " + name)
    point = Runner(core, model_dir / "point.xml", 48, device)
    return tuple(Met(core, size, point, model_dir=model_dir, device=device) for size in (640, AROUND_SIZE))


def install_detector(e, *, original_axis=False, entry_only=False):
    from app.resources import current_camera

    original, original_near = e._detect_faces, e._around_detector
    full, near = load_detectors(ov.Core(), ALT)
    point = full.point
    if e._lock._overlap:
        check_concurrency(e.app.models["recognition"].session, (full.d.session, near.d.session, point))

    def detect(img, detector=None):
        assert detector is None or detector is near
        camera = current_camera()
        if (entry_only and camera != "DoorBell") or (original_axis and camera == "Axis"):
            return original(img, original_near if detector is near else None)
        return (near if detector is not None else full).faces(img)

    e._detect_faces = detect
    e._around_detector = near

    def deny_fallback(*a, **kw):
        raise RuntimeError("device failed during trial")

    e._native_failed = deny_fallback
