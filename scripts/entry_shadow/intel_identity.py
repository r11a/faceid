"""Isolated Intel face-reidentification-retail-0095 identity adapter."""

import hashlib
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np
from app.native_openvino import NativeSession, gpu_precision

EXPECTED = {
    "retail.xml": "ce53d2c9c08c0bd1c1660fb8a5b6d0e3e4ec19eb92f1036d2d83a85e83082dce",
    "retail.bin": "241229ca3d206321868d46ce74a3c0b06c49cea58db7dc70b2e842ff287545d1",
}
# Intel Open Model Zoo 0095 reference points. Preserve the measured float32
# target coordinates before solving the similarity transform in float64.
TARGET = (
    np.float32(
        [
            [0.31556875, 0.46157411],
            [0.68262292, 0.46157411],
            [0.5002625, 0.64050536],
            [0.349471875, 0.82469196],
            [0.65343646, 0.82469196],
        ]
    )
    * 128
)
_CENTER = TARGET.astype(np.float64).mean(0)
_CENTERED = TARGET - _CENTER


def align(bgr, points):
    """Align five landmarks while rejecting reflected or degenerate poses."""
    src = np.asarray(points, np.float64)
    if src.shape != (5, 2) or not np.isfinite(src).all():
        return None
    center = src.mean(0)
    delta = src - center
    energy = (delta * delta).sum()
    if not np.isfinite(energy) or energy < 1:
        return None
    u, scale, vt = np.linalg.svd(delta.T @ _CENTERED)
    rotation = u @ vt
    if np.linalg.det(rotation) < 0 or scale[-1] <= np.finfo(float).eps * scale[0]:
        return None
    transform = rotation * (scale.sum() / energy)
    matrix = np.c_[transform.T, _CENTER - center @ transform]
    return cv2.warpAffine(bgr, matrix, (128, 128), flags=cv2.INTER_LINEAR)


class IntelIdentity:
    """Use one dedicated request under the engine's existing embedding lock."""

    dimensions = 256
    input_size = (128, 128)

    def __init__(self, core, model_dir, device="GPU"):
        paths = Path(model_dir)
        for name, expected in EXPECTED.items():
            path = paths / name
            if path.is_symlink() or not path.is_file():
                raise ValueError(f"Missing or linked identity model: {name}")
            with path.open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
                    raise ValueError(f"Unexpected identity model: {name}")
        config = {"NUM_STREAMS": "1"}
        if device.split(".")[0] == "GPU":
            if gpu_precision(core, device=device) != "f16":
                raise RuntimeError("The identity trial requires GPU FP16 support")
            config["INFERENCE_PRECISION_HINT"] = "f16"
        elif device == "CPU":
            config.update(INFERENCE_PRECISION_HINT="f32", INFERENCE_NUM_THREADS=2)
        else:
            raise ValueError("Select an explicit GPU or CPU")
        # The pinned IR exposes these names. NativeSession only needs port
        # metadata, so no second inference backend or graph load is needed.
        ports = SimpleNamespace(
            get_inputs=lambda: [SimpleNamespace(name="0")],
            get_outputs=lambda: [SimpleNamespace(name="658")],
        )
        model = SimpleNamespace(model_file=paths / "retail.xml", session=ports)
        self.session = NativeSession(core, model, device, (1, 3, 128, 128), config)
        self.session.request = self.session.compiled.create_infer_request()
        self._infer(np.zeros(self.session.static_shape, np.float32))

    def _infer(self, blob):
        (output,) = self.session.run(None, {self.session.inputs[0].name: blob})
        if output.shape != (1, self.dimensions, 1, 1):
            raise ValueError("Unexpected Intel identity output shape")
        vector = np.asarray(output, np.float32).ravel()
        norm = np.linalg.norm(vector)
        if not np.isfinite(norm) or norm <= 0:
            raise ValueError("Invalid Intel identity vector")
        return vector / norm

    def signature(self, bgr, face):
        if bgr.dtype != np.uint8 or bgr.ndim != 3 or bgr.shape[2] != 3 or not bgr.size:
            raise ValueError("Expected a nonempty uint8 BGR frame")
        crop = align(bgr, face.kps)
        if crop is None:
            return None
        # This IR consumes unscaled BGR pixels, including at enrollment.
        return self._infer(cv2.dnn.blobFromImage(crop, 1, self.input_size))

    def get(self, bgr, face):
        vector = self.signature(bgr, face)
        if vector is None:
            raise ValueError("Invalid landmarks for Intel identity")
        face.embedding = vector
        return vector
