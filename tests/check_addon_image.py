"""Offline smoke check of the actual add-on image; run only inside Docker."""
import json
import hashlib
import math
from pathlib import Path
import re
import ssl
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
from unittest.mock import patch


def check_native_cpu(directory):
    """Exercise both native inference sessions on tiny deterministic local ONNX graphs."""
    import numpy as np
    import onnx
    import onnxruntime as ort
    from onnx import TensorProto, helper
    from app.hardware import auto_cpu_threads, cpu_budget
    from app.native_openvino import prepare_sessions

    threads = auto_cpu_threads(cpu_budget())
    ort_options = ort.SessionOptions()
    ort_options.intra_op_num_threads = threads
    models = {}
    sizes = {"detection": 8, "recognition": 4}
    for task, size in sizes.items():
        shape = [1, 3, size, size]
        graph = helper.make_graph(
            [helper.make_node("Add", ["pixels", "pixels"], ["doubled"]),
             helper.make_node("Relu", ["doubled"], ["positive"])],
            task, [helper.make_tensor_value_info("pixels", TensorProto.FLOAT, shape)],
            [helper.make_tensor_value_info(name, TensorProto.FLOAT, shape)
             for name in ("doubled", "positive")])
        path = directory / f"{task}.onnx"
        model = helper.make_model(graph, opset_imports=[helper.make_opsetid("", 13)], ir_version=8)
        onnx.save(model, path)
        session = ort.InferenceSession(str(path), ort_options, providers=["CPUExecutionProvider"])
        models[task] = SimpleNamespace(session=session, model_file=path, input_size=(size, size))

    native, _, _ = prepare_sessions(models, "CPU", sizes["detection"], directory, cpu_threads=threads)
    for task, session in native.items():
        assert session.device.split(".")[0] == "CPU"
        assert int(session.compiled.get_property("INFERENCE_NUM_THREADS")) == threads
        n = sizes[task]
        feed = {"pixels": np.linspace(-1, 1, 3 * n * n, dtype=np.float32).reshape(1, 3, n, n)}
        outputs = ["positive", "doubled"]  # Exercise named outputs in non-model order.
        expected = models[task].session.run(outputs, feed)
        actual = session.run(outputs, feed)
        for reference, value in zip(expected, actual, strict=True):
            np.testing.assert_array_equal(value, reference)


def check_liveness_model(root):
    """Run the pinned real PAD graph on synthetic pixels; this is not an accuracy test.

    Contract: facenox/face-antispoof-onnx at the Dockerfile's pinned commit,
    src/inference/preprocess.py, src/inference/inference.py and demo.py.
    https://github.com/facenox/face-antispoof-onnx/tree/2d4b33a3c0ba6e27772ac3a9b48ec495bf5c1dad
    """
    import cv2
    import numpy as np
    from app.liveness import LivenessDetector

    path = root / 'models/liveness.onnx'
    with path.open('rb') as model:
        digest = hashlib.file_digest(model, 'sha256').hexdigest()
    assert digest == 'fde20585635cae62ed1d41796f76b6f8bc4b92cd91ec1cf0f1bc6485d2d587a9'
    detector = LivenessDetector(model_path=str(path), cpu_threads=1, cpu_allow_spinning=False)
    assert detector.prepare(), detector.last_error
    session = detector._runtime()
    inputs, outputs = session.get_inputs(), session.get_outputs()
    assert len(inputs) == len(outputs) == 1
    assert inputs[0].type == 'tensor(float)' and list(inputs[0].shape[1:]) == [3, 128, 128]
    assert len(inputs[0].shape) == 4 and len(outputs[0].shape) == 2 and outputs[0].shape[1] == 2

    y, x = np.indices((160, 192))
    image = np.stack((x, y, (x + y) % 256), axis=2).astype(np.uint8)
    face = SimpleNamespace(bbox=np.asarray([40, 35, 120, 115]))
    crop, face_px = detector._crop(image, face.bbox)
    assert face_px == 80
    # Hand-derived 1.5x square crop: center (80,75), side 120.
    np.testing.assert_array_equal(crop, image[15:135, 20:140])
    expected = cv2.resize(image[15:135, 20:140, ::-1], (128, 128), interpolation=cv2.INTER_LANCZOS4)
    expected = expected.transpose(2, 0, 1).astype(np.float32)[None] / 255.
    tensor = detector._preprocess(crop)
    np.testing.assert_array_equal(tensor, expected)
    assert tensor.dtype == np.float32 and np.isfinite(tensor).all()
    assert 0 <= tensor.min() <= tensor.max() <= 1
    logits = session.run(None, {inputs[0].name: tensor})[0]
    assert logits.shape == (1, 2) and np.isfinite(logits).all()
    difference = float(logits[0, 0]) - float(logits[0, 1])  # real, spoof
    expected_score = 1 / (1 + math.exp(-max(-50., min(50., difference))))
    result = detector.analyze(image, face)
    assert result['state'] in ('live', 'spoof'), result
    assert result['score'] == round(expected_score, 4)
    assert result['live'] is (expected_score >= .5)


root = Path('/opt/faceid')
sys.path.insert(0, str(root))
import app.main
import app.webui
import app.mqtt_listener
from app.access1_setup import prepare_certificate
from websockets.legacy.client import connect

import addon_runtime
from openvino import Core
assert app.ENTRY8 and app.ENTRY8_DOOR and app.FACE_VECTOR_SIZE == 256
assert not app.main.DIAGNOSTIC_ONLY
core = Core()
for model in ("met-medium.onnx", "point.xml", "retail.xml"):
    graph = core.read_model(str(root / "models" / model))
    assert core.compile_model(graph, "CPU").outputs
assert Path(app.main.__file__).resolve().is_relative_to(root)
index = (root / 'static/index.html').read_text()
assets = re.findall(r'(?:src|href)=["\'](?:\./)?(assets/[^"\']+)["\']', index)
assert assets and all((root / 'static' / asset).is_file() for asset in assets)
subprocess.run(['bash', '-n', '/run.sh'], check=True)
assert Path('/run.sh').read_text().startswith('#!/usr/bin/with-contenv bashio\n')
assert ssl.VERIFY_X509_PARTIAL_CHAIN
with tempfile.TemporaryDirectory(prefix='faceid-image-') as temporary:
    check_liveness_model(root)
    check_native_cpu(Path(temporary))
    integration = SimpleNamespace(path=Path(temporary) / 'access1.json', _lock=threading.RLock())
    with patch('app.access1_setup.addon_hostname', return_value='local-faceid-ci'):
        prepared = prepare_certificate(integration)
        key = Path(prepared['tls_key'])
        original = key.read_bytes()
        assert key.stat().st_mode & 0o777 == 0o600
        assert prepare_certificate(integration)['certificate'] == prepared['certificate']
        assert key.read_bytes() == original
        assert 'PRIVATE KEY' not in prepared['certificate']
print('Packaged application imports, static assets, startup shell and certificate creation/reuse: PASS')
print('Packaged OpenVINO CPU detector/recognizer graphs: warmed, thread budget checked, outputs equal to ORT CPU')
print('Packaged pinned PAD model: checksum, RGB tensor contract and real inference passed (synthetic input; not accuracy validation)')
