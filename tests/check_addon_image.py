"""Offline smoke check of the actual add-on image; run only inside Docker."""
import json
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


root = Path('/opt/faceid')
sys.path.insert(0, str(root))
import app.main
import app.webui
import app.mqtt_listener
from app.access1_setup import prepare_certificate
from websockets.legacy.client import connect

assert Path(app.main.__file__).resolve().is_relative_to(root)
index = (root / 'static/index.html').read_text()
assets = re.findall(r'(?:src|href)=["\'](?:\./)?(assets/[^"\']+)["\']', index)
assert assets and all((root / 'static' / asset).is_file() for asset in assets)
subprocess.run(['bash', '-n', '/run.sh'], check=True)
assert Path('/run.sh').read_text().startswith('#!/usr/bin/with-contenv bashio\n')
assert ssl.VERIFY_X509_PARTIAL_CHAIN
with tempfile.TemporaryDirectory(prefix='faceid-image-') as temporary:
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
